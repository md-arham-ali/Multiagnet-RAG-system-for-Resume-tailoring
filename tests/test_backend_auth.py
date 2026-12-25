"""
Auth store logic: one SQLite file (backend/auth/db.py), no server, no models.

config.KB_AUTH_DIR is redirected at a tmp_path per test, which is why the path
of accounts.db is resolved inside each call rather than captured at import
time. The old tokens.json / requests.json / profiles.json are only read by the
one-time import, which has its own section.

The second half covers the rest of the data layer the same way: the atomic JSON
helpers (backend/jsonstore.py), the gap-answer profile store
(learning/profile_store.py) and the learning store (learning/store.py,
learning/context_builder.py). Every path points into tmp_path; the vector store
is a fake. Logic, storage management, crash safety and writers that clash.

The auth store is also tested through its two consumers, called as plain
functions (no server): backend/deps.py (the 401-vs-403 doors) and
backend/routes/auth.py (AuthError -> HTTP status). The last section is the
export writer (utils/export.py) with its producer (utils/final_review.close_run)
and its reader (the GET /runs/{id}/document route), all under tmp_path.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import config
from backend import account_delete, admin_reads, cv_store, deps, index_erase, jsonstore, logplane
from backend import vectorstore as backend_vectorstore
from backend.auth import crypto, db, profiles, store, throttle, tickets, user_accounts
from backend.jsonstore import read_json, update_json, write_json
from backend.routes import admin_auth, user_auth
from backend.routes import auth as auth_routes
from backend.routes import logs as logs_routes
from backend.routes import profile as profile_routes
from backend.routes import runs as runs_routes
from backend.runs import demo_limit, registry
from learning import context_builder
from learning import profile_store
from learning import store as learning_store
from learning.store import LearningStore
from state.state import CVNode, CVTree, Document, GateFeedback, NodeKind, SectionType
from utils import export, final_review
from utils.cv_handling.cv_edit import render_markdown

_REAL_ERASE_REQUEST = index_erase.request      # `isolated_store` replaces it
ERASE_ASKED: list[int] = []                    # one item per index erase asked for in this test


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "KB_AUTH_DIR", tmp_path / "auth")
    monkeypatch.setattr(config, "ADMIN_TOKEN", "admin-secret")
    monkeypatch.setattr(config, "DEFAULT_RUN_ALLOWANCE", 2)
    # Every auth route now writes an audit line, and LOG_DIR is fixed at
    # import: without this, these tests append to the real logs/logplane/.
    monkeypatch.setattr(logplane, "LOG_DIR", tmp_path / "logplane")
    monkeypatch.setattr(config, "CV_UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(config, "OUTPUTS_DIR", tmp_path / "outputs")
    monkeypatch.setattr(profile_routes, "MANUAL_ENTRIES", tmp_path / "profile" / "manual_entries.json")
    # Deleting a CV or an account deletes files under these three.
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config, "KB_LEARNING_DIR", tmp_path / "learning")
    monkeypatch.setattr(config, "VECTORDB_DIR", tmp_path / "chroma")
    monkeypatch.setattr(config, "PLAN_CACHE_DIR", tmp_path / "plan_cache")
    monkeypatch.setattr(config, "CHECKPOINT_DB", tmp_path / "checkpoints.sqlite")
    # Process-wide state: a test must not start on another one's counts or marks.
    throttle.reset_all()
    tickets.reset()
    demo_limit.reset()
    user_auth._wrong_current.clear()
    admin_auth._wrong_current.clear()
    admin_reads._recorded.clear()
    user_accounts._closing.clear()
    account_delete._dropped.clear()
    # No late clean-up thread: it would wake after monkeypatch is undone and
    # delete from the real stores.
    monkeypatch.setattr(account_delete, "SWEEP_AFTER_SECONDS", ())
    monkeypatch.setattr(profile_routes, "REDROP_DELAYS_SECONDS", ())
    # The same for the index erase: a real one would rewrite the real Chroma file.
    ERASE_ASKED.clear()
    monkeypatch.setattr(index_erase, "request", lambda *args, **kwargs: ERASE_ASKED.append(1))
    monkeypatch.setattr(index_erase, "_due", False)
    monkeypatch.setattr(index_erase, "_running", False)


def test_request_lifecycle_and_token_issue():
    req = store.create_request("alice", "need access")
    assert req["status"] == "pending" and req["token_id"] is None

    token = store.approve_request(req["id"])
    assert token["runs_remaining"] == 2
    assert token["role"] == "user"
    assert len(token["token"]) > 20

    # list_requests must return resolved ones too: the admin UI splits on status
    # itself and renders a resolved table.
    listed = store.list_requests()
    assert len(listed) == 1
    assert listed[0]["status"] == "approved"
    assert listed[0]["token_id"] == token["id"]


def test_double_approve_raises_and_mints_only_one_token():
    req = store.create_request("bob")
    store.approve_request(req["id"])
    with pytest.raises(store.AuthError):
        store.approve_request(req["id"])
    assert len(_tokens()) == 1


def test_reject_then_no_token():
    req = store.create_request("carol")
    store.reject_request(req["id"])
    assert store.list_requests()[0]["status"] == "rejected"
    assert store.resolve_token("anything") is None


@pytest.mark.parametrize("bad", ["", "   ", "x" * 65])
def test_request_input_floor(bad):
    with pytest.raises(store.AuthError):
        store.create_request(bad)


def test_duplicate_pending_request_refused():
    store.create_request("dave")
    with pytest.raises(store.AuthError):
        store.create_request("DAVE")  # case-insensitive


def test_admin_token_resolves_without_file_write():
    ident = store.resolve_token("admin-secret")
    assert ident["role"] == "admin"
    assert ident["runs_remaining"] is None  # frontend hides the pill on exactly this
    assert not db.db_path().exists()        # compared before the database is opened at all


def test_empty_admin_token_never_matches(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_TOKEN", "")
    assert store.resolve_token("") is None
    assert store.resolve_token(None) is None


def test_consume_run_decrements_then_refuses():
    req = store.create_request("erin")
    token = store.approve_request(req["id"])
    assert store.consume_run(token["id"]) is True
    assert store.consume_run(token["id"]) is True
    assert store.consume_run(token["id"]) is False  # allowance spent

    assert store.resolve_token(token["token"])["runs_remaining"] == 0


def test_admin_run_never_decrements():
    for _ in range(5):
        assert store.consume_run(store.ADMIN_TOKEN_ID) is True


def test_refund_restores_one_run():
    req = store.create_request("frank")
    token = store.approve_request(req["id"])
    store.consume_run(token["id"])
    store.refund_run(token["id"])
    assert store.resolve_token(token["token"])["runs_remaining"] == 2


# =============================================================================
# backend/auth/store.py - record shapes, the state machine, leakage, races,
# crash safety, and the two layers that consume it (deps, routes/auth)
# =============================================================================
def _rows(table: str) -> list[dict]:
    """Every column of one accounts.db table, oldest row first: what is stored, not what the store returns."""
    with db.reading() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def _tokens() -> list[dict]:
    return _rows("tokens")


def _requests() -> list[dict]:
    return _rows("requests")


def _sql(statement: str, values: tuple = ()) -> None:
    """Change accounts.db behind the store's back: a row no store call would write."""
    with db.transaction() as conn:
        conn.execute(statement, values)


def _user(name: str = "user", note: str = "") -> dict:
    """Request + approve: the token record. The raw token is only in this answer, never in a row."""
    return store.approve_request(store.create_request(name, note)["id"])


def _status(call) -> int:
    with pytest.raises(HTTPException) as exc:
        call()
    return exc.value.status_code


def _crash(src, dst):
    raise OSError("disk died")


def _all_at_once(target, args_list, timeout=10):
    """Start one daemon thread per args tuple behind a barrier, so they really overlap."""
    barrier = threading.Barrier(len(args_list), timeout=timeout)

    def run(*args):
        barrier.wait()
        target(*args)

    threads = [threading.Thread(target=run, args=args, daemon=True) for args in args_list]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout)
    assert not any(t.is_alive() for t in threads), "a store call never returned (lock held?)"


# --- access requests ---------------------------------------------------------
def test_a_request_record_has_the_full_shape():
    req = store.create_request("  alice  ", "  needs a CV  ")
    assert set(req) == {"id", "kind", "identifier", "note", "status", "created", "resolved", "token_id"}
    assert (req["kind"], req["identifier"], req["note"], req["status"]) == ("signup", "alice", "needs a CV", "pending")
    assert re.fullmatch(r"[0-9a-f]{8}", req["id"])
    assert req["resolved"] is None and req["token_id"] is None
    assert datetime.fromisoformat(req["created"]).tzinfo is not None        # UTC-aware, sortable
    assert _requests() == [req]                                             # what is returned is what is stored


@pytest.mark.parametrize("identifier, note, ok", [
    ("x" * store.MAX_IDENTIFIER, "", True),
    ("x" * (store.MAX_IDENTIFIER + 1), "", False),
    ("   " + "x" * store.MAX_IDENTIFIER + "   ", "", True),                  # measured after the strip
    ("bob", "n" * store.MAX_NOTE, True),
    ("bob", "n" * (store.MAX_NOTE + 1), False),
    ("bob", None, True),                                                    # a missing note is ""
    (None, "", False),
])
def test_the_input_floor_boundaries(identifier, note, ok):
    if ok:
        assert store.create_request(identifier, note)["note"] == (note or "")
        assert len(_requests()) == 1
    else:
        with pytest.raises(store.AuthError):
            store.create_request(identifier, note)
        assert _requests() == []                                            # a refused request writes nothing


def test_the_duplicate_rule_covers_only_pending_requests():
    first = store.create_request("gina")
    store.reject_request(first["id"])
    second = store.create_request("GINA")                                   # a rejected name may ask again
    assert second["id"] != first["id"]
    with pytest.raises(store.AuthError, match="already awaiting"):
        store.create_request(" gina ")                                      # ... once at a time: stripped, any case
    assert [r["status"] for r in _requests()] == ["rejected", "pending"]


def test_the_pending_cap_counts_only_pending_requests(monkeypatch):
    monkeypatch.setattr(store, "MAX_PENDING", 3)
    ids = [store.create_request(f"u{i}")["id"] for i in range(3)]
    with pytest.raises(store.AuthError, match="Too many"):
        store.create_request("overflow")
    store.reject_request(ids[0])
    store.create_request("now-fits")                                        # a resolved request frees a slot
    assert len(_requests()) == 4


def test_list_requests_is_newest_first(monkeypatch):
    stamps = iter(f"2026-10-10T00:00:{i:02d}+00:00" for i in range(20))
    monkeypatch.setattr(store, "_now", lambda: next(stamps))
    a, b, c = (store.create_request(n) for n in ("a", "b", "c"))
    store.approve_request(b["id"])                                          # resolving never reorders
    assert [r["identifier"] for r in store.list_requests()] == ["c", "b", "a"]


# --- approve / reject: the state machine -------------------------------------
def test_an_approved_token_has_the_full_shape_and_links_both_ways(monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_RUN_ALLOWANCE", 5)                 # read at approval, not at import
    req = store.create_request("hana")
    tok = store.approve_request(req["id"])
    assert set(tok) == {"id", "token", "identifier", "profile_id", "role", "runs_remaining", "created", "request_id"}
    assert re.fullmatch(r"t-[0-9a-f]{8}", tok["id"]) and re.fullmatch(r"p-[0-9a-f]{8}", tok["profile_id"])
    assert profiles.profile_for("hana") == tok["profile_id"]                # the account was created with it
    assert re.fullmatch(r"[A-Za-z0-9_-]{43,}", tok["token"])                # token_urlsafe(32): 256 bits
    assert (tok["identifier"], tok["role"], tok["runs_remaining"], tok["request_id"]) == ("hana", "user", 5, req["id"])
    (stored,) = _requests()
    assert (stored["status"], stored["token_id"]) == ("approved", tok["id"])
    datetime.fromisoformat(stored["resolved"])
    (row,) = _tokens()
    assert "token" not in row and {k: row[k] for k in tok if k != "token"} == {k: v for k, v in tok.items() if k != "token"}
    assert (row["token_hash"], row["token_prefix"]) == (crypto.hash_secret(tok["token"]), tok["token"][:6])


def test_tokens_and_ids_are_unique_and_never_the_admin_sentinel():
    toks = [_user(f"u{i}") for i in range(20)]
    assert len({t["token"] for t in toks}) == 20 and len({t["id"] for t in toks}) == 20
    assert store.ADMIN_TOKEN_ID not in {t["id"] for t in toks}
    for t in toks:
        assert store.resolve_token(t["token"])["id"] == t["id"]             # each token opens only its own record


@pytest.mark.parametrize("first, second", [
    ("approve", "approve"), ("approve", "reject"), ("reject", "approve"), ("reject", "reject"),
])
def test_a_resolved_request_is_final(first, second):
    req = store.create_request("ivan")
    getattr(store, f"{first}_request")(req["id"])
    before = (_tokens(), _requests())
    with pytest.raises(store.AuthError, match="already"):
        getattr(store, f"{second}_request")(req["id"])
    assert (_tokens(), _requests()) == before                               # a refused flip writes nothing


@pytest.mark.parametrize("action", ["approve_request", "reject_request"])
def test_an_unknown_request_id_is_refused_and_writes_nothing(action):
    store.create_request("jo")
    with pytest.raises(store.AuthError, match="No such request"):
        getattr(store, action)("deadbeef")
    assert _tokens() == [] and _profiles() == []
    assert _requests()[0]["status"] == "pending"


def test_a_rejected_request_mints_nothing():
    rec = store.reject_request(store.create_request("kai")["id"])
    assert (rec["status"], rec["token_id"]) == ("rejected", None) and rec["resolved"]
    assert _tokens() == [] and _profiles() == []


# --- resolve_token / identity_of: who a credential is, and what leaks --------
def test_resolve_token_matches_whole_tokens_only():
    tok = _user("lee")
    raw = tok["token"]
    assert store.resolve_token(raw)["id"] == tok["id"]
    wrong = [raw[:-1], raw + "x", raw.swapcase(), " " + raw, raw + "\n", tok["id"], tok["identifier"],
             "admin-secret ", "ADMIN-SECRET"]
    for w in wrong:
        if w != raw:
            assert store.resolve_token(w) is None, w


def test_a_blank_token_on_disk_is_never_matched(monkeypatch):
    """Catches an empty credential being looked up: a row holding the hash of "" would then be a master key."""
    monkeypatch.setattr(config, "ADMIN_TOKEN", "")
    _sql("INSERT INTO tokens (id, token_hash, identifier, role) VALUES ('t-blank', ?, 'x', 'admin')", (crypto.hash_secret(""),))
    for raw in ("", None):
        assert store.resolve_token(raw) is None


def test_the_admin_still_gets_in_when_tokens_json_is_corrupt():
    """Catches the admin check moving behind the one-time import, or a corrupt file read as "no tokens"."""
    path = config.KB_AUTH_DIR / "tokens.json"
    path.parent.mkdir(parents=True)
    path.write_text("{oops", encoding="utf-8")
    assert store.resolve_token("admin-secret")["role"] == "admin"           # checked first: the file is not read
    with pytest.raises(db.AuthDbError):
        store.resolve_token("a-user-token")                                 # fails closed, never "no tokens, no check"


def test_the_admin_still_gets_in_when_accounts_db_is_corrupt():
    """Catches a damaged live database locking the admin out, or being replaced by an empty one."""
    tok = _user("lost")
    damaged = b"this is not a database " * 200
    db.db_path().write_bytes(damaged)
    assert store.resolve_token("admin-secret")["role"] == "admin"
    with pytest.raises(db.AuthDbError, match="restore accounts.db") as exc:   # what to do, not only SQLite's words
        store.resolve_token(tok["token"])
    assert "a database" in str(exc.value) and tok["token"] not in str(exc.value)
    with pytest.raises(db.AuthDbError, match="restore accounts.db"):
        db._READY.clear()                                                    # and the same at the next start
        db.ensure_ready()
    assert db.db_path().read_bytes() == damaged                             # left for a person to restore


@pytest.mark.parametrize("opened_by", ["request", "boot"])
def test_a_damaged_database_keeps_its_newest_rows_on_disk(opened_by):
    """Catches the failed open deleting the -wal file: the newest rows live there until a checkpoint (DEC-413)."""
    tok = _user("late")
    path, wal = db.db_path(), Path(f"{db.db_path()}-wal")
    live = sqlite3.connect(path, isolation_level=None)
    live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    live.execute("UPDATE tokens SET last_used_at = 'just now'")
    newest = wal.read_bytes()
    live.close()
    damaged = b"this is not a database " * 200
    path.write_bytes(damaged)
    wal.write_bytes(newest)
    Path(f"{path}-shm").unlink(missing_ok=True)
    with pytest.raises(db.AuthDbError, match="restore accounts.db"):
        if opened_by == "boot":
            db._READY.clear()
            db.ensure_ready()
        else:
            store.resolve_token(tok["token"])
    assert newest and wal.read_bytes() == newest and path.read_bytes() == damaged


def test_the_command_line_explains_a_damaged_page_without_a_traceback(monkeypatch, capsys):
    """Catches a traceback for damage met by a query; other database errors must still show (DEC-413)."""
    def broken(error):
        def read(*args, **kwargs):
            raise error
        return read

    monkeypatch.setattr(admin_cli, "cmd_accounts", broken(sqlite3.DatabaseError("database disk image is malformed")))
    assert admin_cli.main(["accounts"]) == 1
    err = capsys.readouterr().err
    assert "damaged" in err and "restore from backup" in err
    monkeypatch.setattr(admin_cli, "cmd_accounts", broken(sqlite3.IntegrityError("a constraint failed")))
    with pytest.raises(sqlite3.IntegrityError):
        admin_cli.main(["accounts"])


def test_identity_never_carries_the_raw_token():
    tok = _user("mo")
    for record in (tok, store.resolve_token(tok["token"]), store.resolve_token("admin-secret")):
        ident = store.identity_of(record)
        assert set(ident) == {"identifier", "role", "runs_remaining", "token_id", "profile_id"}
        assert tok["token"] not in json.dumps(ident) and "admin-secret" not in json.dumps(ident)
    assert store.identity_of(store.resolve_token("admin-secret")) == {
        "identifier": "admin", "role": "admin", "runs_remaining": None, "token_id": store.ADMIN_TOKEN_ID,
        "profile_id": store.ADMIN_PROFILE_ID}


def test_the_raw_token_is_never_on_disk():
    """Catches a raw token stored or listed anywhere: a copied accounts.db must sign nobody in."""
    tok = _user("nia")
    token_hash = _tokens()[0]["token_hash"]
    on_disk = b"".join(p.read_bytes() for p in config.KB_AUTH_DIR.iterdir())
    assert token_hash.encode() in on_disk                                   # the scan does see the live rows
    assert tok["token"].encode() not in on_disk
    assert b"admin-secret" not in on_disk                                   # the admin token is never persisted
    listed = json.dumps([store.list_requests(), store.list_tokens()])       # the admin lists never re-show it
    assert tok["token"] not in listed and token_hash not in listed


# --- consume_run / refund_run: the allowance ----------------------------------
@pytest.mark.parametrize("remaining", [0, -1, None])
def test_consume_refuses_an_empty_allowance_without_writing(remaining):
    """Catches a spend that takes the counter below zero, or reads an unknown allowance as credit."""
    tok = _user("oz")
    _sql("UPDATE tokens SET runs_remaining = ?", (remaining,))
    before = _tokens()
    assert store.consume_run(tok["id"]) is False
    assert _tokens() == before and before[0]["runs_remaining"] == remaining


def test_unknown_and_admin_ids_change_no_token():
    """Catches a spend or refund whose WHERE clause reaches a token that was not named."""
    _user("pat")
    before = _tokens()
    assert store.consume_run("t-00000000") is False
    store.refund_run("t-00000000")                                          # silently nothing, never an error
    assert store.consume_run(store.ADMIN_TOKEN_ID) is True
    store.refund_run(store.ADMIN_TOKEN_ID)
    assert _tokens() == before


def test_consume_and_refund_touch_only_their_own_token():
    """Catches a spend or refund that moves another token, or any column but the counter."""
    a, b = _user("qa")["id"], _user("qb")["id"]
    before = {t["id"]: t for t in _tokens()}
    store.consume_run(a)
    assert {t["id"]: t for t in _tokens()} == {a: {**before[a], "runs_remaining": 1}, b: before[b]}
    store.refund_run(a)
    assert {t["id"]: t for t in _tokens()} == before


# --- races and crashes --------------------------------------------------------
def test_concurrent_starts_never_spend_more_than_the_allowance():
    tok = _user("race")                                                     # allowance 2
    results = []
    _all_at_once(lambda: results.append(store.consume_run(tok["id"])), [()] * 25)
    assert len(results) == 25 and results.count(True) == 2
    assert _tokens()[0]["runs_remaining"] == 0


def test_a_double_clicked_approve_mints_exactly_one_token_under_load():
    req = store.create_request("dbl")
    minted = []

    def approve():
        try:
            minted.append(store.approve_request(req["id"])["id"])
        except store.AuthError:
            minted.append(None)

    _all_at_once(approve, [()] * 10)
    winners = [m for m in minted if m]
    assert len(minted) == 10 and len(winners) == 1
    assert [t["id"] for t in _tokens()] == winners
    assert _requests()[0]["token_id"] == winners[0]


def test_concurrent_requests_keep_every_name_and_one_of_each_duplicate():
    names = [f"user{i}" for i in range(20)] + ["same"] * 10
    refused = []

    def ask(name):
        try:
            store.create_request(name)
        except store.AuthError:
            refused.append(name)

    _all_at_once(ask, [(n,) for n in names])
    assert sorted(r["identifier"] for r in _requests()) == sorted([f"user{i}" for i in range(20)] + ["same"])
    assert refused == ["same"] * 9


def test_a_crash_mid_write_keeps_the_queue_and_frees_the_lock(monkeypatch):
    """Catches a failed write that is not rolled back, or that keeps the database locked for the next caller."""
    store.create_request("kept")
    real_insert = store._insert_request

    def dies_after_the_insert(conn, record):
        real_insert(conn, record)
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as m:
        m.setattr(store, "_insert_request", dies_after_the_insert)
        with pytest.raises(sqlite3.OperationalError):
            store.create_request("lost")
    assert [r["identifier"] for r in _requests()] == ["kept"]
    _all_at_once(store.create_request, [("after",)])                        # another thread is not locked out
    assert [r["identifier"] for r in _requests()] == ["kept", "after"]


def test_the_store_follows_kb_auth_dir_at_call_time(tmp_path, monkeypatch):
    tok = _user("first-home")
    monkeypatch.setattr(config, "KB_AUTH_DIR", tmp_path / "elsewhere")
    assert store.resolve_token(tok["token"]) is None and store.list_requests() == []
    assert store.consume_run(tok["id"]) is False


def test_an_interrupted_approval_leaves_no_live_token_on_a_pending_request(monkeypatch):   # #63, fixed (DEC-186)
    """Catches an approval split over several transactions: a live token beside a request still pending."""
    req = store.create_request("half")

    def dies(*args, **kwargs):                                              # runs after the profile and token rows
        raise OSError("disk died")

    with monkeypatch.context() as m:
        m.setattr(store, "_resolve", dies)
        with pytest.raises(OSError):
            store.approve_request(req["id"])
    assert _tokens() == [] and _profiles() == []
    assert _requests()[0]["status"] == "pending"
    tok = store.approve_request(req["id"])                                  # the retry is not refused by a leftover
    assert [t["id"] for t in _tokens()] == [tok["id"]]


# --- the one-time import of the old JSON files (DEC-185, DEC-191) ----------------
def _old_files() -> dict[str, list]:
    """The three files as the JSON build left them: one account, and one token from before profiles existed."""
    day = "2026-09-01T00:00:00+00:00"
    return {
        "profiles": [{"profile_id": "p-0000aaaa", "identifier_norm": "jane doe", "display": "Jane Doe", "created": day}],
        "tokens": [
            {"id": "t-0000aaaa", "token": "OLD-RAW-TOKEN-ONE", "identifier": "Jane Doe", "profile_id": "p-0000aaaa",
             "role": "user", "runs_remaining": 1, "created": day, "request_id": "r1"},
            {"id": "t-0000bbbb", "token": "OLD-RAW-TOKEN-TWO", "identifier": "Old Timer", "role": "user",
             "runs_remaining": 2, "created": day, "request_id": "r2"},
        ],
        "requests": [
            {"id": "r1", "kind": "signup", "identifier": "Jane Doe", "note": "hi", "status": "approved", "created": day,
             "resolved": day, "token_id": "t-0000aaaa"},
            {"id": "r2", "identifier": "Old Timer", "note": "", "status": "pending", "created": day, "resolved": None,
             "token_id": None},                                             # queued before `kind` existed
        ],
    }


def _write_old_files(files: dict[str, list]) -> dict[str, bytes]:
    for name, rows in files.items():
        write_json(config.KB_AUTH_DIR / f"{name}.json", rows)
    return _old_bytes()


def _old_bytes() -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in config.KB_AUTH_DIR.glob("*.json")}


def test_the_import_keeps_every_id_and_every_old_token_working():
    """Catches an import that renames an id, drops a row, guesses a value or rewrites the rollback files."""
    old = _old_files()
    before = _write_old_files(old)
    assert _profiles() == old["profiles"]
    assert _requests() == [old["requests"][0], {**old["requests"][1], "kind": "signup"}]
    assert [(t["id"], t["profile_id"], t["runs_remaining"], t["runs_allowed"]) for t in _tokens()] == \
        [("t-0000aaaa", "p-0000aaaa", 1, None), ("t-0000bbbb", None, 2, None)]   # what was given before is unknown
    assert store.resolve_token("OLD-RAW-TOKEN-ONE")["profile_id"] == "p-0000aaaa"
    assert store.resolve_token("OLD-RAW-TOKEN-TWO")["id"] == "t-0000bbbb"
    assert _old_bytes() == before


@pytest.mark.parametrize("text", ["{oops", "", "  \n", "{}"], ids=["corrupt", "empty", "blank", "not-a-list"])
@pytest.mark.parametrize("name", ["profiles", "tokens", "requests"])
def test_a_damaged_old_file_is_refused_never_read_as_empty(name, text):
    """Catches a damaged file imported as "no records": every account in it would silently be gone (DEC-124)."""
    old = _old_files()
    _write_old_files(old)
    (config.KB_AUTH_DIR / f"{name}.json").write_text(text, encoding="utf-8")
    before = _old_bytes()
    with pytest.raises(db.AuthDbError):
        store.list_requests()
    assert not db.db_path().exists() and not db.imported_flag_path().exists()   # nothing half-imported stays
    assert _old_bytes() == before
    _write_old_files(old)
    assert len(_tokens()) == 2                                              # a repaired file is imported next time


@pytest.mark.parametrize("name, bad", [
    ("tokens", {"id": "t-bad", "identifier": "X", "runs_remaining": 1}),
    ("tokens", {"id": "t-bad", "token": "", "identifier": "X"}),
    ("tokens", {"id": "t-0000aaaa", "token": "SECRET-BAD-ROW", "identifier": "X"}),
    ("tokens", {"id": "t-bad", "token": "OLD-RAW-TOKEN-ONE", "identifier": "X"}),
    ("tokens", {"id": "t-bad", "token": "SECRET-BAD-ROW", "identifier": "X", "profile_id": "p-nobody"}),
    ("tokens", {"id": "t-bad", "token": "SECRET-BAD-ROW", "identifier": "X", "runs_remaining": "2"}),
    ("profiles", {"profile_id": "p-bad", "identifier_norm": "jane doe"}),
    ("requests", {"id": "r-bad", "identifier": "X"}),
    ("requests", "not a record"),
], ids=["no-token", "blank-token", "id-twice", "token-twice", "unknown-account", "runs-not-a-number",
        "name-twice", "no-status", "not-an-object"])
def test_one_bad_row_refuses_the_whole_import(name, bad):
    """Catches a half-valid file imported without its bad row, and a raw token quoted in the refusal."""
    old = _old_files()
    old[name].append(bad)
    _write_old_files(old)
    with pytest.raises(db.AuthDbError) as exc:
        store.list_requests()
    assert "SECRET-BAD-ROW" not in str(exc.value) and "OLD-RAW-TOKEN" not in str(exc.value)
    assert not db.db_path().exists()


def test_a_lost_database_is_refused_never_imported_again():
    """Catches a second import from the frozen files: spent runs would come back (DEC-191)."""
    _write_old_files(_old_files())
    assert store.consume_run("t-0000aaaa") is True                          # its last run
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db.db_path()}{suffix}").unlink(missing_ok=True)
    with pytest.raises(db.AuthDbError):
        store.resolve_token("OLD-RAW-TOKEN-ONE")
    assert not db.db_path().exists()


# --- odd credentials --------------------------------------------------------------
@pytest.mark.parametrize("raw", ["pässwörd", "token-✓"])   # #63 item 1, fixed 2026-10-24
def test_a_non_ascii_token_is_simply_unknown(raw):
    _user("uma")
    assert store.resolve_token(raw) is None


# --- the consumers: deps.py (401 vs 403) and routes/auth.py (AuthError -> status)
@pytest.mark.parametrize("header", [
    None, "", "Bearer", "Bearer   ", "Basic admin-secret", "admin-secret", "Token admin-secret", "Bearer wrong",
    "Bearer\tadmin-secret",                                                 # RFC 7235: the separator is a space
    "Bearer admin-secret extra",                                            # a second word is part of the credential
])
def test_require_auth_401s_every_bad_header(header):
    assert _status(lambda: deps.require_auth(header)) == 401


def test_require_auth_strips_and_accepts_any_bearer_case():
    tok = _user("val")
    assert deps.require_auth(f"bearer   {tok['token']}  ") == store.identity_of(tok)


def test_a_valid_non_admin_gets_403_never_401():
    ident = deps.require_auth(f"Bearer {_user('wes')['token']}")
    assert _status(lambda: deps.require_admin(ident)) == 403                # a 401 would sign them out of the app
    assert deps.require_admin(deps.require_auth("Bearer admin-secret"))["role"] == "admin"


def test_the_query_token_door_matches_the_header_door():
    tok = _user("xi")
    assert deps.identity_from_query_token(tok["token"]) == deps.require_auth(f"Bearer {tok['token']}")
    for raw in (None, "", "nope"):
        assert _status(lambda: deps.identity_from_query_token(raw)) == 401


def test_auth_routes_turn_every_store_refusal_into_a_4xx():
    admin = deps.require_auth("Bearer admin-secret")
    ask = lambda name: auth_routes.request_access(auth_routes.AccessRequest(identifier=name))   # noqa: E731
    assert _status(lambda: ask("   ")) == 400
    req = ask("yan")
    assert _status(lambda: ask("YAN")) == 400
    tok = auth_routes.approve(req["id"], admin)
    assert tok["token"] and tok["runs_remaining"] == 2                     # the one time the raw token is returned
    assert _status(lambda: auth_routes.approve(req["id"], admin)) == 409
    assert _status(lambda: auth_routes.reject(req["id"], admin)) == 409
    assert _status(lambda: auth_routes.approve("missing", admin)) == 404   # unknown, not "already decided" (DEC-297)
    assert _status(lambda: auth_routes.reject("missing", admin)) == 404
    assert _status(lambda: auth_routes.login(auth_routes.LoginRequest(token="nope"))) == 401
    assert auth_routes.login(auth_routes.LoginRequest(token=tok["token"])) == store.identity_of(tok)
    assert auth_routes.list_requests(admin) == {"requests": store.list_requests()}


@pytest.mark.parametrize("door", ["login", "header", "query"])   # #63 item 1, fixed 2026-10-24
def test_a_non_ascii_credential_is_a_401_at_every_door(door):
    call = {
        "login": lambda: auth_routes.login(auth_routes.LoginRequest(token="é")),
        "header": lambda: deps.require_auth("Bearer é"),                    # Starlette decodes headers as latin-1
        "query": lambda: deps.identity_from_query_token("é"),
    }[door]
    assert _status(call) == 401


def test_the_admin_sentinel_is_one_value_across_layers():
    admin = deps.require_auth("Bearer admin-secret")
    assert admin["token_id"] == store.ADMIN_TOKEN_ID == registry.ADMIN_TOKEN_ID
    assert registry.owns({"owner": "t-someone"}, admin)                    # admin sees every run
    assert store.consume_run(admin["token_id"]) is True
    assert not db.db_path().exists()                                       # and is never written down


def test_every_real_owner_id_names_its_own_export_folder():
    # The run owner (the account's profile_id since 2026-10-10, "cli" for the
    # CLI) becomes the export folder through export._slug. For ids the system
    # mints the slug must be the identity map, or two owners share a folder.
    owners = [_user(f"o{i}")["profile_id"] for i in range(10)] + [store.ADMIN_PROFILE_ID, "cli"]
    assert [export._slug(o, "unknown") for o in owners] == owners


# =============================================================================
# backend/jsonstore.py - atomic writes, read defaults, the per-path lock
# =============================================================================
def test_read_json_defaults_and_never_shares_the_default(tmp_path):
    missing = tmp_path / "nope.json"
    first = read_json(missing)
    assert first == []
    first.append("leak")
    assert read_json(missing) == []                       # a NEW list per call
    assert read_json(missing, default={}) == {}
    blank = tmp_path / "blank.json"
    blank.write_text("  \n", encoding="utf-8")
    assert read_json(blank) == []                         # whitespace-only counts as empty


def test_read_json_surfaces_a_corrupt_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        read_json(bad)                                    # never silently treated as empty


def test_write_json_round_trips_unicode_and_creates_folders(tmp_path):
    path = tmp_path / "a" / "b" / "data.json"
    data = {"name": "José – data engineer", "skills": ["Python", "SQL"], "n": 3}
    write_json(path, data)
    assert read_json(path) == data
    assert "José" in path.read_text(encoding="utf-8")     # ensure_ascii=False: readable on disk
    assert [p.name for p in path.parent.iterdir()] == ["data.json"]   # the temp file is gone


def test_a_failed_serialisation_leaves_the_old_file_intact(tmp_path):
    path = tmp_path / "data.json"
    write_json(path, {"v": 1})
    with pytest.raises(TypeError):
        write_json(path, {"v": object()})
    assert read_json(path) == {"v": 1}


def test_a_crash_before_the_rename_leaves_the_old_file_intact(tmp_path, monkeypatch):
    path = tmp_path / "data.json"
    write_json(path, {"v": 1})

    def crash(src, dst):
        raise OSError("disk died")

    monkeypatch.setattr(jsonstore.os, "replace", crash)
    with pytest.raises(OSError):
        write_json(path, {"v": 2})
    assert read_json(path) == {"v": 1}                    # readers never see a half-written file


def test_update_json_returns_the_result_and_can_skip_the_write(tmp_path):
    path = tmp_path / "data.json"
    assert update_json(path, lambda d: (None, "nothing")) == "nothing"
    assert not path.exists()                              # data None: no write at all
    assert update_json(path, lambda d: (d + ["a"], len(d) + 1)) == 1
    assert update_json(path, lambda d: (d + ["b"], len(d) + 1)) == 2
    assert read_json(path) == ["a", "b"]
    assert update_json(tmp_path / "obj.json", lambda d: ({**d, "k": 1}, d), default={}) == {}


def test_a_failing_update_writes_nothing_and_frees_the_lock(tmp_path):
    path = tmp_path / "data.json"
    write_json(path, ["a"])

    def boom(d):
        raise RuntimeError("bad edit")

    with pytest.raises(RuntimeError):
        update_json(path, boom)
    assert read_json(path) == ["a"]
    done = threading.Event()
    t = threading.Thread(target=lambda: (update_json(path, lambda d: (d + ["b"], None)), done.set()), daemon=True)
    t.start()
    assert done.wait(5), "the lock was never released"
    assert read_json(path) == ["a", "b"]


def test_two_spellings_of_one_file_share_one_lock(tmp_path):
    (tmp_path / "sub").mkdir()
    direct = tmp_path / "data.json"
    roundabout = tmp_path / "sub" / ".." / "data.json"
    assert jsonstore._lock_for(direct) is jsonstore._lock_for(roundabout)
    assert jsonstore._lock_for(direct) is not jsonstore._lock_for(tmp_path / "other.json")


def test_the_lock_is_reentrant_for_nested_updates(tmp_path):
    path = tmp_path / "data.json"
    result = {}

    def outer():
        result["v"] = update_json(path, lambda d: (d + ["outer"], update_json(path, lambda e: (None, "inner"))))

    t = threading.Thread(target=outer, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "nested update_json on one path deadlocked"
    assert result["v"] == "inner"


def test_concurrent_updates_never_lose_a_write(tmp_path):
    path = tmp_path / "data.json"
    n = 40

    def add(i):
        update_json(path, lambda d: (d + [i], None))

    threads = [threading.Thread(target=add, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(read_json(path)) == list(range(n))


def test_two_writers_never_share_a_temp_file(tmp_path, monkeypatch):
    # Outside update_json (registry logs, profile_store), two write_json calls on
    # one path both write <file>.tmp: one can rename the other's half-written
    # file, or find it already gone.
    temps = []
    real_replace = jsonstore.os.replace
    monkeypatch.setattr(jsonstore.os, "replace", lambda src, dst: (temps.append(str(src)), real_replace(src, dst)))
    path = tmp_path / "data.json"
    write_json(path, {"v": 1})
    write_json(path, {"v": 2})
    assert temps[0] != temps[1]


# --- files the server and a command line both write (DEC-706) --------------------
def _locked_elsewhere(folder: Path) -> bool:
    """Would another process have to wait for this folder now? A second open of it is refused like another process's."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


# Run in two fresh interpreters. Both wait until the other is up, and each sleeps
# between its read and its write: without the lock, rows are lost every time.
_ADD_50_ROWS = """
import sys, time
from pathlib import Path
from backend.jsonstore import update_json

path, me, other = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
up = path.parent.parent
(up / me).touch()
deadline = time.monotonic() + 60
while not (up / other).exists():
    if time.monotonic() > deadline:
        sys.exit("the other process never started")
    time.sleep(0.002)

for n in range(50):
    def add(rows):
        time.sleep(0.002)
        return rows + [f"{me}{n}"], None
    update_json(path, add)
"""


def test_two_processes_adding_to_one_file_keep_every_row(tmp_path):
    """Catches the server and a command-line run dropping each other's saved entries (#121.1)."""
    path = tmp_path / "profile" / "manual_entries.json"
    write_json(path, [])                                  # the lock is on the folder, so it has to be there
    root = Path(__file__).resolve().parents[1]
    procs = [subprocess.Popen([sys.executable, "-c", _ADD_50_ROWS, str(path), me, other], cwd=root,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
             for me, other in (("a", "b"), ("b", "a"))]
    try:
        for proc in procs:
            _, err = proc.communicate(timeout=120)
            assert proc.returncode == 0, err
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    assert sorted(read_json(path)) == sorted(f"{who}{n}" for who in "ab" for n in range(50))


@pytest.mark.parametrize("name, locked", [
    ("manual_entries.json", True), ("corrections.json", True), ("exemplars.json", True), ("run00001.json", False)])
def test_only_the_shared_files_are_locked_against_other_processes(tmp_path, name, locked):
    """Catches a shared file left unlocked, two run logs waiting on each other, or a lock kept after a failed update."""
    seen = []

    def fails(rows):
        seen.append(_locked_elsewhere(tmp_path))
        raise RuntimeError("bad edit")

    with pytest.raises(RuntimeError):
        update_json(tmp_path / name, fails)
    assert seen == [locked] and not _locked_elsewhere(tmp_path)


@pytest.mark.parametrize("inner", ["manual_entries.json", "corrections.json"], ids=["same-file", "same-folder"])
def test_a_nested_update_of_a_shared_file_neither_hangs_nor_frees_it_early(tmp_path, inner):
    """Catches a thread waiting for its own lock for ever, or the inner update opening the file to other processes."""
    path, seen = tmp_path / "manual_entries.json", []

    def change(rows):
        seen.append(update_json(tmp_path / inner, lambda _: (None, "inner")))
        seen.append(_locked_elsewhere(tmp_path))
        return rows + ["outer"], None

    t = threading.Thread(target=update_json, args=(path, change), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "the nested update waits for its own lock"
    assert seen == ["inner", True] and read_json(path) == ["outer"]
    assert not _locked_elsewhere(tmp_path)


def test_a_disk_that_cannot_lock_still_saves(tmp_path, monkeypatch, caplog):
    """Catches every profile save failing on a file system without locks."""
    def refuses(fd, how):
        raise OSError("not supported")

    monkeypatch.setattr(jsonstore, "fcntl", SimpleNamespace(flock=refuses, LOCK_EX=fcntl.LOCK_EX))
    update_json(tmp_path / "manual_entries.json", lambda rows: (rows + ["a"], None))
    assert read_json(tmp_path / "manual_entries.json") == ["a"] and "cannot lock" in caplog.text


# --- what a killed write leaves behind (DEC-707) ---------------------------------
def _left_behind(folder: Path, name: str, hours: float) -> Path:
    path = folder / name
    path.write_text("half a CV", encoding="utf-8")
    then = time.time() - hours * 3600
    os.utime(path, (then, then))
    return path


def test_leftover_temp_files_go_once_they_are_an_hour_old(tmp_path, monkeypatch):
    """Catches a copy of a CV or run log staying for good, or a write in progress or somebody else's file removed (#121.2)."""
    monkeypatch.setattr(jsonstore, "_swept", set())
    real_replace, temps = jsonstore.os.replace, []
    with monkeypatch.context() as patch:                  # the name our own writer gives a temp file
        patch.setattr(jsonstore.os, "replace", lambda src, dst: (temps.append(Path(src).name), real_replace(src, dst)))
        write_json(tmp_path / "elsewhere" / "cv.json", {})
    folder = tmp_path / "store"
    folder.mkdir()
    old = _left_behind(folder, temps[0], 2)
    listed = _left_behind(folder, ".x.json.ab12cd34.tmp", 2)
    fresh = _left_behind(folder, ".y.json.ab12cd34.tmp", 0.5)
    others = [_left_behind(folder, name, 48) for name in (".other.tmp", "x.json.ab12cd34.tmp", "cv.json")]
    write_json(folder / "data.json", {"v": 1})
    assert not old.exists() and not listed.exists()
    assert fresh.exists() and all(p.exists() for p in others)
    _left_behind(folder, fresh.name, 2)                   # the same process, an hour and more later
    write_json(folder / "data.json", {"v": 2})
    assert not fresh.exists() and all(p.exists() for p in others)
    assert read_json(folder / "data.json") == {"v": 2}


def test_a_leftover_that_cannot_be_removed_never_fails_the_write(tmp_path, monkeypatch):
    """Catches a clean-up problem turning every save in that folder into an error."""
    monkeypatch.setattr(jsonstore, "_swept", set())
    stuck = tmp_path / ".x.json.ab12cd34.tmp"
    stuck.mkdir()                                         # unlink on a folder is an OSError
    os.utime(stuck, (0, 0))
    write_json(tmp_path / "data.json", {"v": 1})
    assert read_json(tmp_path / "data.json") == {"v": 1} and stuck.exists()


# =============================================================================
# learning/profile_store.py - gap answers: one JSON file + the profile index
# =============================================================================
class FakeVectorStore:
    def __init__(self, fail=False):
        self.adds = []
        self.fail = fail

    def add(self, collection, ids, texts, metas):
        if self.fail:
            raise RuntimeError("index unavailable")
        self.adds.append((collection, ids, texts, metas))


@pytest.fixture
def manual(tmp_path, monkeypatch):
    path = tmp_path / "profile" / "manual_entries.json"
    monkeypatch.setattr(profile_store, "MANUAL_ENTRIES", path)
    return path


def _answer(requirement="SQL", content="Queried 40M-row tables.", **extra):
    return {"requirement": requirement, "question": f"{requirement}?", "raw_answer": "typed by the human",
            "content": content, "category": "gap_answer", "skills": ["SQL", "Postgres"], **extra}


def test_nothing_usable_writes_nothing_and_indexes_nothing(manual):
    vs = FakeVectorStore()
    assert profile_store.save_gap_answers([_answer(content=""), _answer(content="   "),
                                           {"requirement": "x"}], store=vs) == []
    assert not manual.exists() and vs.adds == []


def test_a_saved_answer_has_the_full_record_shape(manual):
    vs = FakeVectorStore()
    (rec,) = profile_store.save_gap_answers([_answer(), _answer(content="")], store=vs, run_id="r1")
    assert re.fullmatch(r"[0-9a-f]{8}", rec["id"])
    assert (rec["section"], rec["source"], rec["run_id"]) == ("gap_answers", "gap_interview", "r1")
    datetime.fromisoformat(rec["created"])                 # a real ISO timestamp
    assert rec["record"] == {
        "gap_answer_id": rec["id"], "requirement": "SQL", "question": "SQL?",
        "raw_answer": "typed by the human", "content": "Queried 40M-row tables.",
        "category": "gap_answer", "skills": ["SQL", "Postgres"],
    }
    assert read_json(manual) == [rec]


def test_missing_optional_fields_get_safe_defaults(manual):
    (rec,) = profile_store.save_gap_answers([{"content": "Ran Airflow DAGs."}], store=FakeVectorStore())
    assert rec["record"]["requirement"] == "" and rec["record"]["skills"] == [] and rec["run_id"] is None


def test_a_save_appends_and_keeps_every_other_entry(manual):
    other = {"id": "u1", "section": "skills", "record": {"name": "Rust"}}
    write_json(manual, [other])
    profile_store.save_gap_answers([_answer()], store=FakeVectorStore())
    profile_store.save_gap_answers([_answer("Spark", "Used Spark for ETL.")], store=FakeVectorStore())
    entries = read_json(manual)
    assert entries[0] == other
    assert [e["record"]["requirement"] for e in entries[1:]] == ["SQL", "Spark"]


def test_the_index_gets_scalar_metadata_under_the_type_quota(manual):
    vs = FakeVectorStore()
    (rec,) = profile_store.save_gap_answers([_answer()], store=vs)
    ((collection, ids, texts, metas),) = vs.adds
    assert collection == "profile"
    assert ids == [f"gap_answer:{rec['id']}"]
    assert texts == ["Queried 40M-row tables."]
    assert metas == [{"type": "gap_answer", "source_id": rec["id"], "requirement": "SQL",
                      "category": "gap_answer", "skills": "SQL, Postgres"}]
    assert all(isinstance(v, (str, int, float, bool)) for v in metas[0].values())   # Chroma: scalars only


def test_index_gap_answers_with_nothing_touches_no_store():
    assert profile_store.index_gap_answers([], store=None) == 0      # never builds a real VectorStore


def test_ids_stay_unique_across_many_saves(manual):
    vs = FakeVectorStore()
    for i in range(50):
        profile_store.save_gap_answers([_answer(content=f"answer {i}")], store=vs)
    ids = [e["id"] for e in read_json(manual)]
    assert len(set(ids)) == 50


def _second_writer_during_first_write(monkeypatch, other):
    """Start `other` (a second writer, on its own thread) while the first write
    is between its read and its write. A writer holding the file's lock makes it
    wait; an unlocked one lets it land, then overwrites it. The 0.2 s is only the
    window in which an unlocked second writer would finish; the assertion is on data."""
    real_write = jsonstore.write_json
    second = threading.Thread(target=other, daemon=True)

    def write(path, data):
        if second.ident is None:                       # the first write only
            second.start()
            second.join(0.2)
        real_write(path, data)

    monkeypatch.setattr(jsonstore, "write_json", write)
    return second


def test_a_concurrent_profile_edit_is_not_lost(manual, monkeypatch):
    """Catches save_gap_answers writing manual_entries.json outside update_json's lock (#35)."""
    write_json(manual, [])
    route = _second_writer_during_first_write(
        monkeypatch, lambda: update_json(manual, lambda entries: (entries + [{"id": "ui1", "section": "skills"}], None)))
    profile_store.save_gap_answers([_answer()], store=FakeVectorStore())
    route.join(5)
    entries = read_json(manual)
    assert "ui1" in [e["id"] for e in entries] and len(entries) == 2


def test_a_failed_index_does_not_leave_a_half_saved_answer(manual):
    with pytest.raises(RuntimeError):
        profile_store.save_gap_answers([_answer()], store=FakeVectorStore(fail=True))
    # Saved to JSON but missing from the index: never retrieved, and a retry duplicates it.
    assert read_json(manual) == []


class _IndexedVectors(FakeVectorStore):
    """An index that keeps what is live. The first `failures` adds raise although the vector is in: a rebuild may have
    indexed the row meanwhile. `during(ids)` is called inside each add."""

    def __init__(self, failures=0, during=lambda ids: None):
        super().__init__()
        self.failures, self.during = failures, during
        self.tries, self.live, self.deleted = 0, set(), []

    def add(self, collection, ids, texts, metas):
        self.tries += 1
        self.live.update(ids)
        self.during(ids)
        if self.tries <= self.failures:
            raise RuntimeError("index unavailable")

    def delete(self, collection, ids):
        assert collection == "profile"
        self.deleted.append(list(ids))
        self.live.difference_update(ids)


def test_an_answer_survives_one_failed_index_write(manual):
    """Catches a typed answer lost, or saved twice, because an index rebuild went live at that moment (DEC-709)."""
    vs = _IndexedVectors(failures=1)
    (rec,) = profile_store.save_gap_answers([_answer()], store=vs)
    assert vs.tries == 2 and read_json(manual) == [rec]
    assert vs.live == {f"gap_answer:{rec['id']}"} and vs.deleted == []


def test_an_answer_that_cannot_be_indexed_twice_leaves_no_row_and_then_no_vector(manual, monkeypatch):
    """Catches a vector with no row on file (nothing could find it to delete it), or another entry going with it (DEC-709)."""
    other = {"id": "u1", "owner": "p-b", "section": "skills", "record": {"name": "Rust"}}
    write_json(manual, [other])
    vs, on_file, real = _IndexedVectors(failures=2), [], _IndexedVectors.delete
    vs.live.add("skill:u1")

    def delete(collection, ids):
        on_file.append(read_json(manual))
        real(vs, collection, ids)

    monkeypatch.setattr(vs, "delete", delete, raising=False)
    with pytest.raises(RuntimeError, match="index unavailable"):
        profile_store.save_gap_answers([_answer()], store=vs)
    assert vs.tries == 2 and read_json(manual) == [other]
    assert vs.live == {"skill:u1"}
    assert on_file == [[other]]                            # the row first: a rebuild cannot bring the vector back


@pytest.mark.parametrize("broken", ["file", "index"])
def test_a_clean_up_that_fails_too_still_reports_the_index_error(manual, broken):
    """Catches the caller told about the clean-up instead of what went wrong, or a vector dropped while its row stays."""
    vs = _IndexedVectors(failures=2)
    if broken == "file":                                   # damaged just before the row is taken back out
        vs.during = lambda ids: manual.write_text("{oops", encoding="utf-8") if vs.tries == 2 else None
    else:
        def delete(collection, ids):
            raise OSError("no index to delete from")
        vs.delete = delete
    with pytest.raises(RuntimeError, match="index unavailable"):
        profile_store.save_gap_answers([_answer()], store=vs)
    if broken == "file":
        assert vs.deleted == []
    else:
        assert read_json(manual) == []


def test_an_answer_deleted_while_it_is_embedded_leaves_no_vector(manual):
    """Catches a deleted account's answer staying searchable for good, or the answer beside it losing its vector (DEC-709)."""
    def deleted_now(ids):
        gone = ids[0].split(":", 1)[1]
        update_json(manual, lambda rows: ([r for r in rows if r["id"] != gone], None))

    vs = _IndexedVectors(during=deleted_now)
    gone, kept = profile_store.save_gap_answers([_answer(), _answer("Spark", "Used Spark for ETL.")], store=vs)
    assert vs.tries == 1 and read_json(manual) == [kept]
    assert vs.deleted == [[f"gap_answer:{gone['id']}"]] and vs.live == {f"gap_answer:{kept['id']}"}


# =============================================================================
# learning/store.py + learning/context_builder.py - per-agent learning records
# =============================================================================
@pytest.fixture
def learning_dir(tmp_path, monkeypatch):
    path = tmp_path / "learning"
    monkeypatch.setattr(config, "KB_LEARNING_DIR", path)
    return path


def test_an_agent_with_no_history_loads_empty(learning_dir):
    assert learning_store.load_learning("critic") == {"exemplars": [], "corrections": [], "feedback": []}


def test_exemplars_corrections_and_feedback_round_trip(learning_dir):
    ex = learning_store.save_exemplar("document", {"jd": "DE"}, "a CV", feedback="good")
    co = learning_store.save_correction("document", "old line", "new line", "too vague",
                                        extra={"run_id": "r1", "gate": "gate4_document"})
    fb = learning_store.append_feedback("document", {"score": 4, "note": "ok"})
    loaded = learning_store.load_learning("document")
    assert loaded == {"exemplars": [ex], "corrections": [co], "feedback": [fb]}
    assert (ex["input_context"], ex["generated_output"], ex["feedback"]) == ({"jd": "DE"}, "a CV", "good")
    assert (co["before"], co["after"], co["reason"], co["run_id"]) == ("old line", "new line", "too vague", "r1")
    for rec in (ex, co, fb):
        assert rec["agent_name"] == "document"
        datetime.fromisoformat(rec["timestamp"])
    assert learning_store.save_exemplar("critic", "i", "o")["feedback"] == ""      # None -> ""


def test_each_agent_keeps_its_own_history(learning_dir):
    learning_store.save_exemplar("critic", "i", "o")
    learning_store.save_correction("document", "a", "b", "r")
    assert learning_store.load_learning("critic")["corrections"] == []
    assert learning_store.load_learning("document")["exemplars"] == []
    assert (learning_dir / "critic" / "exemplars.json").is_file()


def test_records_append_in_order_and_survive_a_crash_before_the_rename(learning_dir, monkeypatch):
    for i in range(3):
        learning_store.save_exemplar("critic", f"in {i}", f"out {i}")
    with monkeypatch.context() as m:            # scoped: undo() would also drop the learning_dir patch
        m.setattr("os.replace", lambda src, dst: (_ for _ in ()).throw(OSError("disk died")))
        with pytest.raises(OSError):
            learning_store.save_exemplar("critic", "in 3", "out 3")
    assert [e["input_context"] for e in learning_store.load_learning("critic")["exemplars"]] == ["in 0", "in 1", "in 2"]


def test_a_single_object_file_and_blank_jsonl_lines_are_tolerated(learning_dir):
    d = learning_dir / "critic"
    d.mkdir(parents=True)
    (d / "exemplars.json").write_text('{"generated_output": "one"}', encoding="utf-8")
    (d / "corrections.json").write_text("", encoding="utf-8")
    (d / "feedback.jsonl").write_text('{"a": 1}\n\n   \n{"a": 2}\n', encoding="utf-8")
    loaded = learning_store.load_learning("critic")
    assert loaded["exemplars"] == [{"generated_output": "one"}]
    assert loaded["corrections"] == []
    assert loaded["feedback"] == [{"a": 1}, {"a": 2}]


def test_concurrent_feedback_appends_keep_every_line(learning_dir):
    n = 30
    threads = [threading.Thread(target=learning_store.append_feedback, args=("critic", {"i": i}), daemon=True)
               for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(r["i"] for r in learning_store.load_learning("critic")["feedback"]) == list(range(n))


def test_a_whitespace_only_learning_file_reads_as_empty(learning_dir):
    d = learning_dir / "critic"
    d.mkdir(parents=True)
    (d / "corrections.json").write_text("\n", encoding="utf-8")
    assert learning_store.load_learning("critic")["corrections"] == []


def test_a_concurrent_exemplar_is_not_lost(learning_dir, monkeypatch):
    """Catches _append_json_list's read-modify-write running without the file's lock (audit #12)."""
    path = learning_dir / "critic" / "exemplars.json"
    other = _second_writer_during_first_write(
        monkeypatch, lambda: learning_store._append_json_list(path, {"generated_output": "other run"}))
    learning_store.save_exemplar("critic", "mine", "mine")
    other.join(5)
    outputs = [e["generated_output"] for e in learning_store._read_json_list(path)]
    assert sorted(outputs) == ["mine", "other run"]


@pytest.mark.parametrize("save", ["correction", "feedback"])
def test_caller_fields_never_overwrite_the_core_keys(learning_dir, save):
    if save == "correction":
        rec = learning_store.save_correction("document", "old", "new", "why",
                                             extra={"after": "forged", "agent_name": "critic"})
        assert (rec["after"], rec["agent_name"]) == ("new", "document")
    else:
        rec = learning_store.append_feedback("document", {"agent_name": "critic", "timestamp": "1999"})
        assert rec["agent_name"] == "document" and rec["timestamp"] != "1999"


def test_the_run_log_store_appends_one_row_per_run(learning_dir):
    log = LearningStore()
    assert log.path == learning_dir / "records.jsonl"
    assert log.all_records() == []
    log.record({"run_id": "r1", "fit": 0.5, "note": "café"})
    log.record({"run_id": "r2"})
    assert [r["run_id"] for r in log.all_records()] == ["r1", "r2"]
    assert LearningStore(path=learning_dir / "other.jsonl").all_records() == []    # its own file


def test_context_builder_formatting_is_capped_and_empty_safe():
    assert context_builder._format([], []) == ""
    text = context_builder._format([{"generated_output": "x" * 500}],
                                   [{"before": "b" * 300, "after": "a" * 300, "reason": "r"}])
    lines = text.splitlines()
    assert lines[0] == "Relevant past examples:" and len(lines[1]) == len("  - ") + 200
    assert lines[2] == "Corrections to keep in mind:"
    assert lines[3] == "  - was: " + "b" * 120 and lines[4] == "    now: " + "a" * 120 + " (r)"
    assert context_builder.estimate_tokens("") == 1 and context_builder.estimate_tokens("x" * 400) == 100


@pytest.mark.xfail(strict=True, raises=NotImplementedError,
                   reason="learning/context_builder.build_context is not written yet (Instructions #20)")
def test_build_context_returns_a_small_relevant_slice_under_budget(learning_dir):
    for i in range(30):
        learning_store.save_exemplar("document", {"role": "data engineer"}, f"example {i} " * 20)
    full = context_builder._format(learning_store.load_learning("document")["exemplars"], [])
    out = context_builder.build_context("document", "data engineer", token_budget=200)
    assert out and context_builder.estimate_tokens(out) <= 200
    assert len(out) < len(full)                      # a subset, never the whole history



# =============================================================================
# utils/export.py - the approved CV on disk: naming, path safety, atomicity,
# the plain-text rendering; then its producer (final_review.close_run) and its
# reader (the GET /runs/{id}/document route), end to end under tmp_path
# =============================================================================
WHEN = datetime(2026, 10, 10, 23, 30, tzinfo=timezone.utc)


@pytest.fixture
def outputs(tmp_path, monkeypatch):
    path = tmp_path / "outputs"
    monkeypatch.setattr(config, "OUTPUTS_DIR", path)
    return path


def _doc(content: str = "# Ana Silva\n\n## Experience\n\n- Built **dbt** models\n", kind: str = "cv") -> Document:
    return Document(kind=kind, content=content)


def _export(doc=None, owner="t-ab12cd34", run_id="9f8e7d6c", role_title="Senior Data Engineer", when=WHEN):
    return export.export_document(doc or _doc(), owner=owner, run_id=run_id, role_title=role_title, when=when)


def _files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# --- naming and content ---------------------------------------------------------
def test_export_writes_the_md_as_delivered_and_a_plain_txt(outputs):
    doc = _doc()
    paths = _export(doc)
    assert set(paths) == {"md", "txt"}
    assert paths["md"] == outputs / "t-ab12cd34" / "2026-10-10_9f8e7d6c_senior-data-engineer.md"
    assert paths["txt"] == paths["md"].with_suffix(".txt")
    assert paths["md"].read_text(encoding="utf-8") == doc.content           # exactly what the run delivered
    assert paths["txt"].read_text(encoding="utf-8") == export.plain_text(doc.content)
    assert _files(outputs) == ["t-ab12cd34/2026-10-10_9f8e7d6c_senior-data-engineer.md",
                               "t-ab12cd34/2026-10-10_9f8e7d6c_senior-data-engineer.txt"]   # no .tmp left


def test_the_default_date_is_todays_utc_day(outputs):
    before = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    paths = _export(when=None)
    after = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert paths["md"].name.split("_")[0] in {before, after}                # a midnight tick can't flake it


def test_unicode_and_line_endings_survive_in_the_md(outputs):
    content = "# José Müller\r\n\r\n- Cut cost by 20 % — €40k\n"
    paths = _export(_doc(content))
    assert paths["md"].read_bytes() == content.encode("utf-8")              # the md is never reformatted
    txt = paths["txt"].read_text(encoding="utf-8")
    assert "\r" not in txt and "José Müller" in txt and "€40k" in txt


def test_missing_parts_fall_back_to_readable_names(outputs):
    assert _export(_doc(kind="cover_letter"), owner="", run_id="", role_title=None)["md"] == \
        outputs / "unknown" / "2026-10-10_run_cover_letter.md"
    assert _export(Document(kind="", content="x"), owner="cli", run_id="r1", role_title="   ")["md"].name == \
        "2026-10-10_r1_document.md"


@pytest.mark.parametrize("text, expected", [
    ("Senior Data Engineer", "senior-data-engineer"),
    ("ML/AI Engineer (m/f/d)", "ml-ai-engineer-m-f-d"),
    ("José Müller", "jos-m-ller"),
    ("C++ / C#", "c-c"),
    ("snake_case-ok", "snake_case-ok"),
    ("../../etc/passwd", "etc-passwd"),
    ("..", None),
    ("", None),
    (None, None),
    ("数据工程师", None),
])
def test_slug(text, expected):
    assert export._slug(text, "fallback") == (expected or "fallback")


def test_slug_is_capped_and_never_ends_on_a_dash():
    assert export._slug("a" * 100, "f") == "a" * 40
    assert export._slug("a" * 39 + " b", "f") == "a" * 39                   # the cut lands on the dash
    assert export._slug("x" * 10, "f", limit=4) == "xxxx"


# --- path safety and isolation -------------------------------------------------
@pytest.mark.parametrize("hostile", [
    "../../outside", "/etc/passwd", "..", "a/../../b", "~root", "C:\\Windows\\x", "\x00evil", ".hidden",
])
def test_no_caller_text_climbs_out_of_outputs(outputs, hostile):
    paths = _export(owner=hostile, run_id=hostile, role_title=hostile)
    root = outputs.resolve()
    for p in paths.values():
        assert p.resolve().parent.parent == root                            # exactly outputs/<owner>/<file>
        assert not p.parent.name.startswith(".")
    assert len(_files(outputs)) == 2
    assert all(f.startswith("outputs/") for f in _files(outputs.parent))    # nothing written beside outputs/


def test_two_owners_never_share_a_folder(outputs):
    a = _export(_doc("A's CV"), owner="t-aaaaaaaa")
    b = _export(_doc("B's CV"), owner="t-bbbbbbbb")                         # same run id, day and role
    assert a["md"].parent != b["md"].parent
    assert (a["md"].read_text(encoding="utf-8"), b["md"].read_text(encoding="utf-8")) == ("A's CV", "B's CV")


def test_re_exporting_a_run_replaces_its_pair_and_other_runs_stay(outputs):
    first = _export(_doc("v1"), run_id="r1")
    other = _export(_doc("other"), run_id="r2")
    again = _export(_doc("v2"), run_id="r1")
    assert first == again and again["md"].read_text(encoding="utf-8") == "v2"
    assert other["md"].read_text(encoding="utf-8") == "other"
    assert len(_files(outputs)) == 4


def test_the_kind_fallback_is_slugged_too(outputs):
    # The docstring promises every path part is slugged; with no role title the
    # file name falls back to Document.kind, used raw.
    paths = _export(_doc(kind="../../../escaped"), role_title=None)
    root = outputs.resolve()
    assert all(p.resolve().parent.parent == root for p in paths.values())


# --- crash safety ----------------------------------------------------------------
def test_a_crash_before_the_rename_keeps_the_previous_export(outputs, monkeypatch):
    first = _export(_doc("v1"))
    with monkeypatch.context() as m:
        m.setattr(export.os, "replace", _crash)
        with pytest.raises(OSError):
            _export(_doc("v2"))
    assert first["md"].read_text(encoding="utf-8") == "v1"
    assert first["txt"].read_text(encoding="utf-8") == export.plain_text("v1")


@pytest.mark.parametrize("failing", [".txt", ".md"])                        # .txt is written first, .md second (DEC-703)
def test_a_failed_export_leaves_no_half_pair(outputs, monkeypatch, failing):
    real = export._atomic_write

    def one_fails(path, text):
        if path.suffix == failing:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(export, "_atomic_write", one_fails)
    with pytest.raises(OSError):
        _export()
    assert _files(outputs) == []                                            # no file a run event never points at


# --- plain_text ----------------------------------------------------------------
@pytest.mark.parametrize("md, txt", [
    ("# Ana Silva", "Ana Silva\n"),
    ("###### Deep", "Deep\n"),
    ("####### seven", "####### seven\n"),                                   # not a Markdown heading: kept
    ("#hashtag", "#hashtag\n"),                                             # no space: not a heading
    ("- Built **dbt** models", "• Built dbt models\n"),
    ("* star bullet", "• star bullet\n"),
    ("-5% churn", "-5% churn\n"),                                           # a minus sign, not a bullet
    ("a@b.c | github  ", "a@b.c | github\n"),                               # the Markdown line break goes
    ("- **Languages:** Python | SQL", "• Languages: Python | SQL\n"),
    ("\n\n# A\n\n\n", "A\n"),
    ("", "\n"),
])
def test_plain_text(md, txt):
    assert export.plain_text(md) == txt


def _cv_tree() -> CVTree:
    def n(node_id, kind, stype, depth, parent, text="", title="", attrs=None, children=None):
        return CVNode(node_id=node_id, kind=kind, section_type=stype, depth=depth, parent_id=parent,
                      title=title, text=text, raw_text=text, attrs=attrs or {}, children=children or [])

    S_, E_, B_, I_ = NodeKind.SECTION, NodeKind.ENTRY, NodeKind.BULLET, NodeKind.ITEM
    H, E, K = SectionType.HEADER, SectionType.EXPERIENCE, SectionType.SKILLS
    header = n("header", S_, H, 1, "cv", "Header", "Header", children=[
        n("header.i0", I_, H, 2, "header", "Ana Silva"),
        n("header.i1", I_, H, 2, "header", "ana@mail.com | github.com/ana"),
        n("header.i2", I_, H, 2, "header", "Berlin"),
    ])
    experience = n("experience", S_, E, 1, "cv", "Experience", "Experience", children=[
        n("experience.0", E_, E, 2, "experience", "Data Engineer | Acme | 2021 – 2024", "Data Engineer", children=[
            n("experience.0.b0", B_, E, 3, "experience.0", "Cut pipeline cost by 30% (€40k/yr)"),
            n("experience.0.b1", B_, E, 3, "experience.0", "Built dbt models for 12 teams"),
        ]),
        n("experience.i0", I_, E, 2, "experience", "Open to relocation"),
    ])
    skills = n("skills", S_, K, 1, "cv", "Technical Skills", "Technical Skills", children=[
        n("skills.0", E_, K, 2, "skills", "Languages: stale joined text", "Languages",
          attrs={"group": "Languages"}, children=[
              n("skills.0.i0", I_, K, 3, "skills.0", "Python"),
              n("skills.0.i1", I_, K, 3, "skills.0", "SQL"),
          ]),
    ])
    root = n("cv", NodeKind.CV, SectionType.OTHER, 0, None, title="cv.pdf", children=[header, experience, skills])
    return CVTree(source_file="cv.pdf", root=root)


def test_plain_text_strips_every_markup_render_markdown_emits():
    # Cross-layer: plain_text only knows the markup cv_edit.render_markdown
    # emits. If the renderer gains a new construct, this pins the drift.
    md = render_markdown(_cv_tree())
    assert export.plain_text(md) == (
        "Ana Silva\n"
        "\n"
        "ana@mail.com | github.com/ana\n"
        "Berlin\n"
        "\n"
        "Experience\n"
        "\n"
        "Data Engineer | Acme | 2021 – 2024\n"
        "• Cut pipeline cost by 30% (€40k/yr)\n"
        "• Built dbt models for 12 teams\n"
        "\n"
        "• Open to relocation\n"
        "\n"
        "Technical Skills\n"
        "\n"
        "• Languages: Python | SQL\n"
    )


def test_plain_text_is_idempotent_and_keeps_every_line():
    md = render_markdown(_cv_tree())
    once = export.plain_text(md)
    assert export.plain_text(once) == once
    assert len(once.splitlines()) == len(md.strip().splitlines())          # markup goes, lines never do


# --- the producer (final_review.close_run) and the reader (download route) -----
def _gate4(decision, revision=0, **kw) -> dict:
    return GateFeedback(gate="gate4_document", decision=decision, revision=revision, **kw).model_dump()


def _values(*answers, document="# Ana\n\n- Built **dbt** models\n", role="Data Engineer") -> dict:
    # Dicts, the way a checkpoint can hand them back: close_run must accept both.
    return {
        "gate_feedback": [GateFeedback(gate="gate1_requirements", decision="approve").model_dump(), *answers],
        "document": None if document is None else _doc(document).model_dump(),
        "requirements": {"role_title": role, "requirements": []},
    }


@pytest.fixture
def no_learning(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "KB_LEARNING_DIR", tmp_path / "learning")
    return tmp_path / "learning"


@pytest.mark.parametrize("answers, exported", [
    ([_gate4("approve")], True),
    ([_gate4("edit", edited_payload={"content": "x", "draft": "y"})], True),
    ([_gate4("reject", 0), _gate4("approve", 1)], True),                    # the latest answer decides
    ([_gate4("approve", 0), _gate4("reject", 1)], False),                   # a reject at the cap is not saved
    ([], False),                                                            # gate 4 never answered
])
def test_close_run_exports_only_an_approved_document(outputs, no_learning, answers, exported):
    final = final_review.close_run(_values(*answers), owner="t-owner001", run_id="r1", live=False)
    if not exported:
        assert final["export"] is None and not outputs.exists()
        return
    assert set(final["export"]) == {"md", "txt"}
    md, txt = (outputs / final["export"][k] for k in ("md", "txt"))
    assert re.fullmatch(r"t-owner001/\d{4}-\d{2}-\d{2}_r1_data-engineer\.md", final["export"]["md"])
    assert final["export"]["txt"] == final["export"]["md"][:-3] + ".txt"
    assert md.read_text(encoding="utf-8") == "# Ana\n\n- Built **dbt** models\n"
    assert txt.read_text(encoding="utf-8") == "Ana\n\n• Built dbt models\n"
    json.dumps(final)                                                       # rides on run_done: JSON-safe
    assert final["learning"].startswith("skipped") and not no_learning.exists()   # offline: no learning write


def test_close_run_with_no_document_or_no_role_still_behaves(outputs, no_learning):
    assert final_review.close_run(_values(_gate4("approve"), document=None),
                                  owner="o", run_id="r1", live=False)["export"] is None
    final = final_review.close_run(_values(_gate4("approve"), role=None), owner="o", run_id="r2", live=False)
    assert final["export"]["md"].endswith("_r2_cv.md")                      # falls back to the document kind


def _serve(monkeypatch, record):
    monkeypatch.setattr(runs_routes.registry, "get", lambda rid: record if rid == record["id"] else None)
    monkeypatch.setattr(runs_routes.registry, "load_log", lambda rid: None)


def test_the_download_route_serves_exactly_what_close_run_saved(outputs, no_learning, monkeypatch):
    owner = store.identity_of(_user("dl"))
    final = final_review.close_run(_values(_gate4("approve")), owner=owner["profile_id"], run_id="r1", live=False)
    _serve(monkeypatch, {"id": "r1", "owner": owner["profile_id"], "events": [{"type": "run_done", "final": final}]})
    for fmt, media in (("md", "text/markdown"), ("txt", "text/plain")):
        resp = runs_routes.download_document("r1", owner, fmt)
        assert Path(resp.path).resolve() == (outputs / final["export"][fmt]).resolve()
        assert resp.media_type.startswith(media)
    assert final["export"]["md"].startswith(owner["profile_id"] + "/")     # the owner's own folder
    stranger = store.identity_of(_user("stranger"))
    assert _status(lambda: runs_routes.download_document("r1", stranger, "md")) == 403
    runs_routes.download_document("r1", deps.require_auth("Bearer admin-secret"), "md")   # admin sees all


@pytest.mark.parametrize("events", [
    [],                                                                     # unfinished
    [{"type": "run_done", "final": None, "final_error": "OSError: disk full"}],
    [{"type": "run_done", "final": {"review": {"approved": False}, "export": None}}],
    [{"type": "run_done", "final": {"export": {"md": "../outside.md"}}}],   # forged: climbs out
    [{"type": "run_done", "final": {"export": {"md": "/etc/hosts"}}}],      # forged: absolute
    [{"type": "run_done", "final": {"export": {"md": "o/gone.md"}}}],       # recorded, then deleted
])
def test_the_download_route_404s_anything_not_saved_inside_outputs(outputs, monkeypatch, events):
    outputs.mkdir()
    (outputs.parent / "outside.md").write_text("not yours", encoding="utf-8")
    _serve(monkeypatch, {"id": "r1", "owner": "x", "events": events})
    admin = deps.require_auth("Bearer admin-secret")
    assert _status(lambda: runs_routes.download_document("r1", admin, "md")) == 404


# =============================================================================
# Backend storage, as of 2026-10-12: the account store (backend/auth/profiles.py),
# top-ups and the legacy-token backfill in backend/auth/store.py, the log plane
# (backend/logplane.py + routes/logs.py), CV storage (backend/cv_store.py), run
# logs (backend/runs/registry.py), Build-Profile entries (routes/profile.py),
# the shared vector store (backend/vectorstore.py) and path containment
# (backend/deps.py). Every path is redirected into tmp_path by isolated_store.
# =============================================================================
def _profiles() -> list[dict]:
    return _rows("profiles")


def _audit() -> list[dict]:
    path = logplane.LOG_DIR / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _scope(profile_id: str, role: str = "user") -> deps.Scope:
    return deps.Scope(profile_id=profile_id, role=role)


# --- backend/auth/profiles.py: one account per normalised name ---------------
@pytest.mark.parametrize("typed", ["Jane Doe", "jane  doe", "  JANE DOE ", "Ｊａｎｅ　Ｄｏｅ", "jane\tdoe"])
def test_every_spelling_of_a_name_normalises_to_one_key(typed):
    assert profiles.normalise_identifier(typed) == "jane doe"         # NFKC + casefold + collapsed whitespace


def test_casefold_not_lower_decides_sameness():
    assert profiles.normalise_identifier("Straße") == profiles.normalise_identifier("STRASSE")


@pytest.mark.parametrize("bad", ["", "   ", "x" * 65, "a:b", "admin", " ROOT ", "System", "ＡＤＭＩＮ"])
def test_unusable_or_reserved_names_are_refused(bad):
    with pytest.raises(profiles.ProfileError):
        profiles.normalise_identifier(bad)


def test_profile_for_finds_but_never_creates():
    assert profiles.profile_for("Jane Doe") is None
    assert _profiles() == []
    pid = profiles.create_profile("Jane Doe")
    assert profiles.profile_for("JANE  doe") == pid


def test_a_profile_record_has_its_shape_and_a_minted_id():
    pid = profiles.create_profile("  Jane Doe  ")
    (rec,) = _profiles()
    assert set(rec) == {"profile_id", "identifier_norm", "display", "created"}
    assert re.fullmatch(r"p-[0-9a-f]{8}", pid) and rec["profile_id"] == pid
    assert (rec["identifier_norm"], rec["display"]) == ("jane doe", "Jane Doe")
    assert "jane" not in pid                                            # never derived from the typed name
    datetime.fromisoformat(rec["created"])


def test_create_refuses_any_spelling_of_an_existing_account():
    profiles.create_profile("Jane Doe")
    for other in ("jane doe", "JANE  DOE", "Ｊａｎｅ Ｄｏｅ"):
        with pytest.raises(profiles.ProfileError):
            profiles.create_profile(other)
    assert len(_profiles()) == 1


def test_get_or_create_is_idempotent_across_spellings():
    first = profiles.get_or_create_profile("Jane Doe")
    assert profiles.get_or_create_profile("jane   DOE") == first and len(_profiles()) == 1
    assert profiles.get_or_create_profile("Bob") != first


def test_concurrent_creates_of_one_name_make_one_account():
    created, refused = [], []

    def create():
        try:
            created.append(profiles.create_profile("Jane Doe"))
        except profiles.ProfileError:
            refused.append(1)

    _all_at_once(create, [()] * 12)
    assert len(created) == 1 and len(refused) == 11 and len(_profiles()) == 1
    got = []
    _all_at_once(lambda: got.append(profiles.get_or_create_profile("Bob")), [()] * 12)
    assert len(set(got)) == 1 and len(_profiles()) == 2


@pytest.mark.parametrize("name", ["admin", " ROOT ", "ＡＤＭＩＮ", "a:b", "ß" * 40],
                         ids=["admin", "root", "fullwidth-admin", "colon", "casefolds-past-64"])
def test_a_name_no_account_could_have_is_refused_at_request_time(name):
    with pytest.raises(store.AuthError):
        store.create_request(name)


def test_two_spellings_of_one_name_are_one_pending_request():
    store.create_request("Jane Doe")
    with pytest.raises(store.AuthError):
        store.create_request("jane  doe")


# --- backend/auth/store.py: signup -> profile, top-ups, the legacy backfill ---
def test_approving_a_second_spelling_of_an_account_is_refused_and_mints_nothing():
    _user("Jane Doe")
    req = store.create_request("JANE  DOE")                            # the open queue never says an account exists
    with pytest.raises(store.AuthError, match="already exists"):
        store.approve_request(req["id"])
    assert len(_tokens()) == 1 and len(_profiles()) == 1
    assert [r["status"] for r in _requests()] == ["approved", "pending"]   # the second is still the admin's to reject


def test_a_topup_request_has_its_shape_and_is_one_per_token():
    ident = store.identity_of(_user("tia"))
    req = store.create_topup_request(ident, "  need 3 more  ")
    assert (req["kind"], req["token_id"], req["identifier"], req["note"], req["status"]) == \
        ("topup", ident["token_id"], "tia", "need 3 more", "pending")
    with pytest.raises(store.AuthError, match="already awaiting"):
        store.create_topup_request(ident)
    with pytest.raises(store.AuthError):
        store.create_topup_request(store.identity_of(_user("tom")), "n" * (store.MAX_NOTE + 1))


def test_approving_a_topup_adds_to_the_same_token_and_mints_nothing(monkeypatch):
    tok = _user("uma2")
    store.consume_run(tok["id"])
    store.consume_run(tok["id"])
    req = store.create_topup_request(store.identity_of(tok))
    monkeypatch.setattr(config, "DEFAULT_RUN_ALLOWANCE", 3)
    result = store.approve_request(req["id"])
    assert "token" not in result                                        # the caller already holds it
    assert (result["id"], result["profile_id"], result["runs_remaining"]) == (tok["id"], tok["profile_id"], 3)
    assert len(_tokens()) == 1 and len(_profiles()) == 1
    (topup,) = [r for r in _requests() if r["kind"] == "topup"]
    assert (topup["status"], topup["token_id"]) == ("approved", tok["id"])


def test_a_topup_for_a_vanished_token_is_refused_and_stays_pending():
    tok = _user("val2")
    req = store.create_topup_request(store.identity_of(tok))
    _sql("DELETE FROM tokens")
    with pytest.raises(store.AuthError, match="no longer exists"):
        store.approve_request(req["id"])
    assert [r["status"] for r in _requests() if r["kind"] == "topup"] == ["pending"]


def _legacy_token(identifier: str, raw: str, token_id: str = "t-legacy01") -> None:
    """A token issued before profiles existed, as the import leaves it: no profile_id until its next use."""
    _sql("INSERT INTO tokens (id, token_hash, token_prefix, identifier, role, runs_remaining, created, request_id) "
         "VALUES (?, ?, ?, ?, 'user', 2, '2026-09-01T00:00:00+00:00', 'r-old')",
         (token_id, crypto.hash_secret(raw), crypto.token_prefix(raw), identifier))


def test_a_legacy_token_is_backfilled_once_and_persisted():
    _legacy_token("Old Timer", "LEGACY-RAW-TOKEN")
    first = store.resolve_token("LEGACY-RAW-TOKEN")
    assert re.fullmatch(r"p-[0-9a-f]{8}", first["profile_id"])
    assert _tokens()[0]["profile_id"] == first["profile_id"]            # written back, not recomputed per call
    assert store.resolve_token("LEGACY-RAW-TOKEN")["profile_id"] == first["profile_id"]
    assert len(_profiles()) == 1 and store.identity_of(first)["profile_id"] == first["profile_id"]


def test_a_legacy_token_never_lands_on_a_newer_account_with_the_same_name():
    """Catches approval minting a second account under a name a not-yet-backfilled legacy token holds (#68 item 1)."""
    _legacy_token("Jane", "LEGACY-JANE")                                # issued before profiles existed
    with pytest.raises(store.AuthError):
        _user("JANE")                                                  # refused, not split (backend/bugs.md 2026-10-15)
    legacy = store.resolve_token("LEGACY-JANE")
    assert legacy["profile_id"].startswith("p-") and len(_profiles()) == 1


def test_the_admin_has_its_own_sentinel_account_and_no_profile_row():
    admin = store.resolve_token("admin-secret")
    assert admin["profile_id"] == store.ADMIN_PROFILE_ID
    with pytest.raises(profiles.ProfileError):
        profiles.normalise_identifier(admin["identifier"])              # "admin" can never be typed into a signup
    assert not db.db_path().exists()


# --- backend/logplane.py: append-only, filtered, projected --------------------
def test_a_log_entry_has_its_shape_and_lines_append():
    logplane.write("audit", event="login_ok", actor="account", profile_id="p-1", run_id="r1", fields={"x": 1})
    logplane.write("audit", event="login_failed", actor="anonymous")
    first, second = _audit()
    assert set(first) == {"ts", "kind", "event", "profile_id", "run_id", "actor", "fields"}
    assert (first["kind"], first["event"], first["profile_id"], first["run_id"], first["fields"]) == \
        ("audit", "login_ok", "p-1", "r1", {"x": 1})
    assert datetime.fromisoformat(first["ts"]).tzinfo is not None
    assert (second["profile_id"], second["fields"]) == (None, {})


@pytest.mark.parametrize("kind, fields", [("bogus", None), ("audit", {"blob": object()})],
                         ids=["unknown-kind", "unserialisable"])
def test_a_failed_log_write_never_raises_and_writes_nothing(kind, fields):
    logplane.write(kind, event="e", actor="system", fields=fields)
    assert all(p.read_text(encoding="utf-8") == "" for p in logplane.LOG_DIR.glob("*.jsonl"))   # not one line


def test_a_log_write_never_raises_when_the_folder_is_unusable(monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(logplane, "LOG_DIR", blocker / "logplane")
    logplane.write("audit", event="login_ok", actor="account")         # mkdir fails underneath: swallowed


def test_reading_skips_blank_and_corrupt_lines():
    _stamped([("2026-10-12T01:00:00+00:00", "audit", "a", None)])
    with (logplane.LOG_DIR / "audit.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("\n{not json\n   \n")                                   # one bad line never takes out the log
    _stamped([("2026-10-12T02:00:00+00:00", "audit", "b", None)])
    assert [e["event"] for e in logplane.query("audit")["entries"]] == ["b", "a"]


def _stamped(entries):
    """Write entries with chosen timestamps (ts, kind, event, profile_id)."""
    logplane.LOG_DIR.mkdir(parents=True, exist_ok=True)
    for ts, kind, event, pid in entries:
        with (logplane.LOG_DIR / f"{kind}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": ts, "kind": kind, "event": event, "profile_id": pid,
                                 "run_id": None, "actor": "system", "fields": {"secret_field": "x"}}) + "\n")


def test_query_merges_kinds_filters_and_sorts_newest_first():
    _stamped([("2026-10-12T01:00:00+00:00", "audit", "login_ok", "p-a"),
              ("2026-10-12T03:00:00+00:00", "run", "run_start", "p-a"),
              ("2026-10-12T02:00:00+00:00", "audit", "login_ok", "p-b")])
    assert [e["ts"][11:13] for e in logplane.query(None)["entries"]] == ["03", "02", "01"]
    assert [e["profile_id"] for e in logplane.query("audit", profile_id="p-a")["entries"]] == ["p-a"]
    assert [e["event"] for e in logplane.query(None, event="run_start")["entries"]] == ["run_start"]
    assert len(logplane.query(None, since="2026-10-12T02:00:00+00:00")["entries"]) == 2     # inclusive


def test_paging_walks_every_entry_once_with_distinct_timestamps():
    _stamped([(f"2026-10-12T00:00:{i:02d}+00:00", "audit", "login_ok", "p-a") for i in range(7)])
    seen, cursor = [], None
    while True:
        page = logplane.query("audit", cursor=cursor, limit=3)
        seen += [e["ts"] for e in page["entries"]]
        if page["next_cursor"] is None:
            break
        cursor = page["next_cursor"]
    assert seen == sorted(seen, reverse=True) and len(seen) == len(set(seen)) == 7


@pytest.mark.parametrize("asked, got", [(0, 1), (-5, 1), (10_000, logplane.MAX_LIMIT)])
def test_the_limit_is_clamped(asked, got):
    _stamped([(f"2026-10-12T00:{i // 60:02d}:{i % 60:02d}+00:00", "audit", "e", None) for i in range(got + 1)])
    assert len(logplane.query("audit", limit=asked)["entries"]) == got


def test_paging_never_skips_entries_that_share_a_timestamp():
    _stamped([("2026-10-12T00:00:01+00:00", "audit", "e", None)]
             + [("2026-10-12T00:00:02+00:00", "audit", "e", None)] * 3
             + [("2026-10-12T00:00:03+00:00", "audit", "e", None)])
    seen, cursor = 0, None
    while True:
        page = logplane.query("audit", cursor=cursor, limit=2)
        seen += len(page["entries"])
        if page["next_cursor"] is None:
            break
        cursor = page["next_cursor"]
    assert seen == 5


def test_a_user_sees_only_their_own_allowlisted_projected_entries():
    _stamped([("2026-10-12T01:00:00+00:00", "audit", "login_ok", "p-a"),
              ("2026-10-12T02:00:00+00:00", "audit", "forbidden", "p-a"),
              ("2026-10-12T03:00:00+00:00", "audit", "some_new_event", "p-a"),     # no allowlist: hidden
              ("2026-10-12T04:00:00+00:00", "audit", "login_ok", "p-b"),
              ("2026-10-12T05:00:00+00:00", "audit", "login_failed", None)])
    entries = logplane.for_user("p-a")["entries"]
    assert [e["event"] for e in entries] == ["forbidden", "login_ok"]
    for e in entries:
        assert set(e) == {"ts", "kind", "event", "run_id", "fields"}      # no actor, no profile_id
        assert "secret_field" not in e["fields"]                          # only allowlisted fields survive


def test_the_allowlist_exposes_no_content_or_credential_field():
    exposed = set().union(*logplane._USER_VISIBLE_FIELDS.values())
    assert not exposed & {"token", "token_id", "identifier", "note", "content", "text", "answer", "cv", "ip"}


def test_every_event_the_backend_writes_has_a_projection_entry():
    # Fail-closed hides an unlisted event from its own account; this keeps the
    # design's "a user sees own logins, access decisions, exports" true as
    # events are added.
    written = set()
    for path in (Path(__file__).resolve().parent.parent / "backend").rglob("*.py"):
        written |= set(re.findall(r'event="(\w+)"', path.read_text(encoding="utf-8")))
    assert written and written <= set(logplane._USER_VISIBLE_FIELDS), sorted(written - set(logplane._USER_VISIBLE_FIELDS))


def test_auth_routes_log_ids_never_names_notes_or_tokens():
    req = auth_routes.request_access(auth_routes.AccessRequest(identifier="Secret Person", note="call 555-0199"))
    tok = auth_routes.approve(req["id"], store.identity_of(store.resolve_token("admin-secret")), authorization="Bearer admin-secret")
    with pytest.raises(HTTPException):
        auth_routes.login(auth_routes.LoginRequest(token="typed-wrong-token-xyz"))
    ident = auth_routes.login(auth_routes.LoginRequest(token=tok["token"]))
    auth_routes.request_more(auth_routes.TopupRequest(note="private reason"), ident)
    text = (logplane.LOG_DIR / "audit.jsonl").read_text(encoding="utf-8")
    for secret in ("Secret Person", "555-0199", "typed-wrong-token-xyz", tok["token"], "private reason", "admin-secret"):
        assert secret not in text, secret
    events = {e["event"]: e for e in _audit()}
    assert set(events) == {"request_access", "request_approved", "login_failed", "login_ok", "request_more"}
    assert events["request_approved"]["profile_id"] == tok["profile_id"]  # about the approved account, not the admin
    assert events["login_ok"]["profile_id"] == events["request_more"]["profile_id"] == tok["profile_id"]


def test_the_log_routes_scope_users_and_open_everything_to_the_admin():
    _stamped([("2026-10-12T01:00:00+00:00", "audit", "login_ok", "p-a"),
              ("2026-10-12T02:00:00+00:00", "audit", "login_ok", "p-b")])
    mine = logs_routes.logs_mine(_scope("p-a"))
    assert [e["ts"][11:13] for e in mine["entries"]] == ["01"]
    admin = store.identity_of(store.resolve_token("admin-secret"))
    assert len(logs_routes.admin_logs(admin)["entries"]) == 2
    assert logs_routes.admin_logs(admin, profile_id="p-b")["entries"][0]["profile_id"] == "p-b"


def test_an_unknown_log_kind_is_a_client_error_not_a_500():
    assert _status(lambda: logs_routes.logs_mine(_scope("p-a"), kind="bogus")) == 400


# --- backend/cv_store.py: one owner's CVs, two-step commit --------------------
PDF = b"%PDF-1.4 a test cv"


@pytest.fixture
def cv_parse(monkeypatch):
    """pypdf and the CV parser replaced: n pages, and a tree with these sections."""
    import pypdf
    from utils.cv_handling import cv_extract

    knobs = SimpleNamespace(pages=1, sections=[SectionType.HEADER, SectionType.EXPERIENCE], lines=["a line"],
                            unreadable=False)

    class FakeReader:
        def __init__(self, path):
            if knobs.unreadable:
                raise ValueError("EOF marker not found")
            self.pages = [None] * knobs.pages

    def fake_parse(path):
        kids = [CVNode(node_id=s.value, kind=NodeKind.SECTION, section_type=s, depth=1, parent_id="cv")
                for s in knobs.sections]
        root = CVNode(node_id="cv", kind=NodeKind.CV, section_type=SectionType.OTHER, depth=0, children=kids)
        return CVTree(source_file=path.name, root=root), knobs.lines

    monkeypatch.setattr(pypdf, "PdfReader", FakeReader)
    monkeypatch.setattr(cv_extract, "parse_cv", fake_parse)
    monkeypatch.setattr(cv_store, "_build_preview", lambda tree, lines: {"sections": [], "warnings": []})
    return knobs


def _cv_files(owner: str) -> list[str]:
    d = config.CV_UPLOADS_DIR / owner / "cv"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


@pytest.mark.parametrize("call", [
    lambda o: cv_store.current_summary(o), lambda o: cv_store.resolve_path(o),
    lambda o: cv_store.confirm(o, "x"), lambda o: cv_store.delete(o, "x"),
    lambda o: cv_store.ingest_pending(o, PDF, "cv.pdf", 4), lambda o: cv_store.holds(o, "x"),
    lambda o: cv_store.delete_all(o), lambda o: cv_store.export_index(o), lambda o: list(cv_store.export_files(o)),
    lambda o: cv_store.is_older(o, "x"), lambda o: cv_store.was_replaced(o, "x"),
], ids=["summary", "resolve", "confirm", "delete", "ingest", "holds", "delete-all", "export-index", "export-files",
        "is-older", "was-replaced"])
@pytest.mark.parametrize("owner", ["", None])
def test_every_cv_store_door_refuses_a_missing_owner(call, owner):
    with pytest.raises(ValueError):
        call(owner)
    assert not config.CV_UPLOADS_DIR.exists()                          # never a shared, unnamespaced folder


def test_an_upload_is_pending_until_confirmed_and_stored_under_its_hash(cv_parse):
    summary, preview = cv_store.ingest_pending("p-a", PDF, "My CV (final).pdf", 4)
    sha = hashlib.sha256(PDF).hexdigest()[:12]
    assert set(summary) == {"id", "filename", "size_bytes", "pages", "uploaded_at"}
    assert (summary["id"], summary["filename"], summary["size_bytes"], summary["pages"]) == (sha, "My CV (final).pdf", len(PDF), 1)
    assert _cv_files("p-a") == sorted(["index.json", f"{sha}.pdf"])     # no .tmp left, no user text in the name
    assert cv_store.current_summary("p-a") is None and cv_store.resolve_path("p-a") is None
    assert cv_store.confirm("p-a", sha) == summary
    path, info = cv_store.resolve_path("p-a")
    assert path == config.CV_UPLOADS_DIR / "p-a" / "cv" / f"{sha}.pdf" and path.read_bytes() == PDF
    assert info == summary == cv_store.current_summary("p-a")
    assert "stored_name" not in json.dumps(info) and "status" not in info


def test_a_new_upload_evicts_the_old_pending_one_but_never_the_confirmed(cv_parse):
    a, _ = cv_store.ingest_pending("p-a", PDF + b"A", "a.pdf", 4)
    cv_store.confirm("p-a", a["id"])
    b, _ = cv_store.ingest_pending("p-a", PDF + b"B", "b.pdf", 4)
    c, _ = cv_store.ingest_pending("p-a", PDF + b"C", "c.pdf", 4)
    assert _cv_files("p-a") == sorted(["index.json", f"{a['id']}.pdf", f"{c['id']}.pdf"])
    with pytest.raises(cv_store.CvReplaced):                            # evicted, and still known as hers (DEC-424)
        cv_store.confirm("p-a", b["id"])
    assert cv_store.confirm("p-b", b["id"]) is None                     # to anyone else it never existed
    again, _ = cv_store.ingest_pending("p-a", PDF + b"B", "b.pdf", 4)   # uploaded again: usable, and now c is the replaced one
    assert not cv_store.was_replaced("p-a", b["id"]) and cv_store.was_replaced("p-a", c["id"])
    assert cv_store.confirm("p-a", b["id"]) == again
    cv_store.confirm("p-a", a["id"])
    assert cv_store.current_summary("p-a")["id"] == a["id"]


def test_re_uploading_the_current_cv_is_a_no_op(cv_parse):
    a, _ = cv_store.ingest_pending("p-a", PDF, "a.pdf", 4)
    cv_store.confirm("p-a", a["id"])
    before = read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json")
    cv_store.ingest_pending("p-a", PDF, "renamed.pdf", 4)
    assert read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json") == before    # never demoted to pending
    assert cv_store.current_summary("p-a")["filename"] == "a.pdf"


@pytest.mark.parametrize("knob, error", [
    ({"unreadable": True}, cv_store.CvUnreadable),
    ({"pages": 5}, cv_store.CvTooManyPages),
    ({"lines": []}, cv_store.CvNoText),
    ({"sections": [SectionType.HEADER]}, cv_store.CvNoSections),
], ids=["unreadable", "too-many-pages", "no-text", "no-sections"])
def test_a_refused_upload_leaves_nothing_on_disk_and_the_index_untouched(cv_parse, knob, error):
    a, _ = cv_store.ingest_pending("p-a", PDF, "a.pdf", 4)
    cv_store.confirm("p-a", a["id"])
    before = read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json")
    for k, v in knob.items():
        setattr(cv_parse, k, v)
    with pytest.raises(error):
        cv_store.ingest_pending("p-a", PDF + b"new", "b.pdf", 4)
    assert _cv_files("p-a") == sorted(["index.json", f"{a['id']}.pdf"])
    assert read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json") == before


@pytest.mark.parametrize("when", ["before-it-is-read", "while-it-is-read"])
def test_an_upload_still_on_its_way_never_brings_a_deleted_account_back(cv_parse, monkeypatch, when):
    """Catches a slow upload saving a CV for an account whose delete has already emptied the folder."""
    cv_store.confirm("p-a", cv_store.ingest_pending("p-a", PDF, "a.pdf", 4)[0]["id"])
    folder = config.CV_UPLOADS_DIR / "p-a"

    def delete(*args):                                                   # what account_delete does, in its order
        assert user_accounts.begin_closing("p-a")
        cv_store.delete_all("p-a")
        assert not folder.exists()
        return {"sections": [], "warnings": []}

    if when == "before-it-is-read":
        delete()
    else:
        monkeypatch.setattr(cv_store, "_build_preview", delete)          # the last step before the PDF is stored
    with pytest.raises(cv_store.CvAccountClosing):
        cv_store.ingest_pending("p-a", PDF + b"late", "late.pdf", 4)
    assert not folder.exists()
    monkeypatch.setattr(cv_store, "_build_preview", lambda *args: {"sections": [], "warnings": []})
    cv_store.ingest_pending("p-b", PDF, "b.pdf", 4)                      # nobody else is refused
    assert len(_cv_files("p-b")) == 2


@pytest.mark.parametrize("step", ["_build_preview", "write_json"])       # before the PDF is moved into place, and after
def test_a_failure_after_the_file_is_stored_leaves_no_orphan(cv_parse, monkeypatch, step):
    """Catches a failed upload leaving a PDF with no index entry, out of reach of its owner's own delete."""
    def broken(*args):
        raise RuntimeError("step failed")

    monkeypatch.setattr(cv_store, step, broken)
    with pytest.raises(RuntimeError):
        cv_store.ingest_pending("p-a", PDF, "a.pdf", 4)
    assert _cv_files("p-a") == []                                       # "nothing partial is left on disk"


def test_one_owner_can_never_confirm_or_delete_anothers_cv(cv_parse):
    a, _ = cv_store.ingest_pending("p-a", PDF, "a.pdf", 4)
    before = _cv_files("p-a"), read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json")
    assert cv_store.confirm("p-b", a["id"]) is None and cv_store.delete("p-b", a["id"]) is False
    assert (_cv_files("p-a"), read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json")) == before
    assert not (config.CV_UPLOADS_DIR / "p-b" / "cv" / "index.json").exists()   # a refused write creates nothing


def test_deleting_the_current_cv_clears_it_everywhere(cv_parse):
    a, _ = cv_store.ingest_pending("p-a", PDF, "a.pdf", 4)
    cv_store.confirm("p-a", a["id"])
    assert cv_store.delete("p-a", a["id"]) is True
    assert _cv_files("p-a") == ["index.json"]
    assert cv_store.current_summary("p-a") is None and cv_store.resolve_path("p-a") is None
    assert read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json")["current_id"] is None


def test_a_cv_file_lost_from_under_its_index_is_no_cv(cv_parse):
    a, _ = cv_store.ingest_pending("p-a", PDF, "a.pdf", 4)
    cv_store.confirm("p-a", a["id"])
    (config.CV_UPLOADS_DIR / "p-a" / "cv" / f"{a['id']}.pdf").unlink()
    assert cv_store.resolve_path("p-a") is None                        # a run never starts on a missing file


@pytest.mark.skipif(not config.CV_DEFAULT_PATH.is_file(), reason="no sample CV PDF on this machine (git-ignored)")
def test_the_sample_cv_ingests_for_real():
    summary, preview = cv_store.ingest_pending("p-real", config.CV_DEFAULT_PATH.read_bytes(), "CV_test.pdf", 50)
    assert summary["pages"] >= 1 and preview["sections"]
    assert all({"type", "title", "entries"} <= set(s) for s in preview["sections"])


# --- backend/runs/registry.py: run logs on disk --------------------------------
def _run(run_id="r1", owner="p-a", started="2026-10-12T01:00:00+00:00", **extra) -> dict:
    return {"id": run_id, "job_description": "jd " * 60, "mode": "offline", "started": started, "owner": owner,
            "token_id": "t-1", "cv": {"id": "x"}, "sample_cv": False, "events": [], "cv_path": "/srv/uploads/p-a/cv/x.pdf",
            "lock": threading.Lock(), "gate_event": threading.Event(), "thread": None, **extra}


def test_a_saved_run_log_keeps_exactly_its_record_fields():
    registry.save_log(_run(events=[{"type": "run_done"}]))
    data = read_json(config.RUNS_DIR / "r1.json")
    assert set(data) == {"id", "job_description", "mode", "started", "owner", "token_id", "cv", "sample_cv", "events", "pace"}
    assert "cv_path" not in data                                        # no server path leaves the server
    assert registry.load_log("r1") == data


@pytest.mark.parametrize("crafted", ["../outside", "../../etc/passwd", "/tmp/outside", "..", "sub/../../outside"])
def test_a_crafted_run_id_never_reads_outside_the_runs_folder(tmp_path, crafted):
    config.RUNS_DIR.mkdir(parents=True)
    write_json(tmp_path / "outside.json", {"id": "outside", "owner": "p-a", "events": []})
    assert registry.load_log(crafted) is None


@pytest.mark.parametrize("damaged", ["", "  \n", '{"id": "r1", "owner": "p-'], ids=["empty", "blank", "truncated"])
def test_a_damaged_run_log_reads_as_unknown(damaged):
    config.RUNS_DIR.mkdir(parents=True)
    (config.RUNS_DIR / "r1.json").write_text(damaged, encoding="utf-8")
    assert registry.load_log("r1") is None


def test_list_for_scopes_by_profile_and_sorts_newest_first():
    for run_id, owner, hour in (("a1", "p-a", "01"), ("b1", "p-b", "02"), ("a2", "p-a", "03")):
        registry.save_log(_run(run_id, owner, f"2026-10-12T{hour}:00:00+00:00", events=[{"type": "run_done"}]))
    write_json(config.RUNS_DIR / "legacy.json", {"id": "legacy", "started": "2026-10-12T04:00:00+00:00", "events": []})
    (config.RUNS_DIR / "corrupt.json").write_text("{nope", encoding="utf-8")
    mine = registry.list_for({"role": "user", "profile_id": "p-a"})
    assert [r["id"] for r in mine] == ["a2", "a1"]                      # own only; no legacy, no corrupt
    assert set(mine[0]) == {"id", "started", "mode", "job_description", "events", "completed", "cv", "sample_cv",
                            "review", "saved", "outcome", "interrupted", "lost"}
    assert len(mine[0]["job_description"]) == 120 and mine[0]["completed"] is True
    admin = registry.list_for({"role": "admin", "profile_id": store.ADMIN_PROFILE_ID})
    assert [r["id"] for r in admin] == ["legacy", "a2", "b1", "a1"]


def test_ownership_is_the_profile_not_the_token():
    record = {"owner": "p-a", "token_id": "t-old"}
    assert registry.owns(record, {"role": "user", "profile_id": "p-a", "token_id": "t-new"})   # survives a re-issue
    assert not registry.owns(record, {"role": "user", "profile_id": "p-b", "token_id": "t-old"})
    assert not registry.owns(None, {"role": "admin", "profile_id": store.ADMIN_PROFILE_ID})
    assert not registry.owns({"id": "legacy"}, {"role": "user", "profile_id": "p-a"})


def test_pruning_keeps_every_live_run_and_the_newest_finished_ones(monkeypatch):
    monkeypatch.setattr(registry, "MAX_RETAINED", 2)
    monkeypatch.setattr(registry, "_runs", {})
    for i in range(5):
        registry._runs[f"d{i}"] = {"id": f"d{i}", "started": f"2026-10-12T0{i}:00:00", "done": True}
    registry._runs["live"] = {"id": "live", "started": "2026-10-11T00:00:00", "done": False}
    registry._prune()
    assert set(registry._runs) == {"d3", "d4", "live"}


def test_a_retried_start_is_remembered_per_owner_until_it_expires(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(registry.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(registry, "_seen", {})
    registry.remember("p-a", "req-1", "run-1")
    registry.remember("p-a", None, "run-x")                             # no client id: nothing to remember
    assert registry.seen("p-a", "req-1") == "run-1" and registry.seen("p-b", "req-1") is None
    clock[0] += registry._SEEN_TTL_SECONDS + 1
    assert registry.seen("p-a", "req-1") is None and registry._seen == {}


def test_each_owner_gets_one_start_lock():
    assert registry.owner_lock("p-a") is registry.owner_lock("p-a")
    assert registry.owner_lock("p-a") is not registry.owner_lock("p-b")


def test_an_admin_download_is_logged_against_the_documents_owner(outputs, no_learning, monkeypatch):
    owner = store.identity_of(_user("dlx"))
    final = final_review.close_run(_values(_gate4("approve")), owner=owner["profile_id"], run_id="r1", live=False)
    _serve(monkeypatch, {"id": "r1", "owner": owner["profile_id"], "events": [{"type": "run_done", "final": final}]})
    runs_routes.download_document("r1", store.identity_of(store.resolve_token("admin-secret")), "md")
    (entry,) = [e for e in _audit() if e["event"] == "document_downloaded"]
    assert entry["profile_id"] == owner["profile_id"]


# --- backend/routes/profile.py: Build-Profile entries -------------------------
@pytest.fixture
def entries(tmp_path, monkeypatch):
    path = tmp_path / "profile" / "manual_entries.json"
    monkeypatch.setattr(profile_routes, "MANUAL_ENTRIES", path)
    indexed = []
    monkeypatch.setattr(profile_routes, "_index_in_background", indexed.append)   # never load the embedder
    return SimpleNamespace(path=path, indexed=indexed)


def _entry(section="skills", **record):
    return profile_routes.ProfileEntry(section=section, record=record or {"name": "Rust"})


def test_a_saved_entry_belongs_to_its_account_and_is_indexed(entries):
    new = profile_routes.add_profile_entry(_entry(), _scope("p-a"))
    assert (new["owner"], new["section"], new["record"]) == ("p-a", "skills", {"name": "Rust"})
    assert re.fullmatch(r"[0-9a-f]{8}", new["id"]) and read_json(entries.path) == [new]
    assert entries.indexed == [new]


def test_each_account_sees_only_its_own_entries_and_the_admin_sees_all(entries):
    a = profile_routes.add_profile_entry(_entry(name="A"), _scope("p-a"))
    b = profile_routes.add_profile_entry(_entry(name="B"), _scope("p-b"))
    write_json(entries.path, read_json(entries.path) + [{"id": "gap1", "section": "gap_answers", "record": {}}])
    assert profile_routes.profile_entries(_scope("p-a")) == {"entries": [a]}
    assert profile_routes.profile_entries(_scope("p-b")) == {"entries": [b]}
    admin = profile_routes.profile_entries(_scope(store.ADMIN_PROFILE_ID, "admin"))["entries"]
    assert [e["id"] for e in admin] == [a["id"], b["id"], "gap1"]       # an ownerless entry is admin-only


def _edit(entry_id, entry, scope):
    caller = {"identifier": "x", "role": scope.role, "profile_id": scope.profile_id}
    return profile_routes.edit_profile_entry(entry_id, entry, scope, caller)


def test_an_entry_is_edited_only_by_its_owner_or_the_admin(entries):
    a = profile_routes.add_profile_entry(_entry(name="A"), _scope("p-a"))
    before = read_json(entries.path)
    assert _status(lambda: _edit(a["id"], _entry(name="hacked"), _scope("p-b"))) == 403
    assert read_json(entries.path) == before and len(entries.indexed) == 1
    assert _status(lambda: _edit("nope", _entry(), _scope("p-a"))) == 404
    edited = _edit(a["id"], _entry(name="A2"), _scope("p-a"))
    assert (edited["owner"], edited["record"]) == ("p-a", {"name": "A2"}) and "updated" in edited
    assert entries.indexed[-1] == edited                                # the correction reaches the index
    by_admin = _edit(a["id"], _entry(name="A3"), _scope(store.ADMIN_PROFILE_ID, "admin"))
    assert by_admin["owner"] == "p-a"                                   # an admin edit never moves ownership


def test_concurrent_saves_from_two_accounts_all_land(entries):
    _all_at_once(lambda pid, i: profile_routes.add_profile_entry(_entry(name=str(i)), _scope(pid)),
                 [("p-a" if i % 2 else "p-b", i) for i in range(20)])
    saved = read_json(entries.path)
    assert len(saved) == 20 and len({e["id"] for e in saved}) == 20
    assert sorted(e["record"]["name"] for e in saved if e["owner"] == "p-a") == sorted(str(i) for i in range(20) if i % 2)


# --- backend/vectorstore.py + backend/deps.py: shared store, containment ------
def test_the_process_builds_one_vector_store_however_many_ask(monkeypatch):
    import time as _time
    import vectordb.store as store_mod

    built = []

    class CountingStore:
        def __init__(self, persist_dir=None):
            _time.sleep(0.05)                                           # widen the race
            built.append(persist_dir)

    monkeypatch.setattr(store_mod, "VectorStore", CountingStore)
    monkeypatch.setattr(backend_vectorstore, "_store", None)
    got = []
    _all_at_once(lambda: got.append(backend_vectorstore.get_vector_store()), [()] * 8)
    assert len(built) == 1 and built[0] == config.VECTORDB_DIR and len({id(s) for s in got}) == 1


def test_contained_path_allows_inside_and_refuses_every_way_out(tmp_path):
    root = tmp_path / "root"
    (root / "p-a").mkdir(parents=True)
    assert deps.contained_path(root, "p-a", "cv", "x.pdf") == (root / "p-a" / "cv" / "x.pdf").resolve()
    (root / "link").symlink_to(tmp_path)                                # a symlink that points back out
    for parts in (("..",), ("../outside",), ("p-a", "..", "..", "x"), ("/etc/passwd",), ("link", "x")):
        with pytest.raises(deps.ScopeError):
            deps.contained_path(root, *parts)


def test_a_scope_reaches_only_its_own_subtree(tmp_path):
    root = tmp_path / "root"
    assert _scope("p-a").own(root, "cv") == (root / "p-a" / "cv").resolve()
    with pytest.raises(deps.ScopeError):
        _scope("../p-b").own(root, "cv")


def test_a_scope_is_built_only_from_an_identity_with_a_profile():
    assert deps.require_scope({"role": "user", "profile_id": "p-a"}) == _scope("p-a")
    with pytest.raises(RuntimeError):
        deps.require_scope({"role": "user", "profile_id": None})        # fail closed, never a scope keyed on None


# =============================================================================
# Backend authentication, as of 2026-10-13: who a credential is (the role
# check, a fresh identity per call), the top-up lifecycle beside signups, the
# legacy backfill under load, and the audit line each auth decision leaves.
# Called as plain functions; tests/test_backend_api.py has the HTTP side.
# =============================================================================
_MISSING = object()


def _odd_token(role) -> None:
    """One stored token with a chosen role (or the column's default); profile_id already set, so no backfill runs."""
    _sql("INSERT INTO profiles (profile_id, identifier_norm) VALUES ('p-0dd00001', 'odd')")
    _sql("INSERT INTO tokens (id, token_hash, identifier, profile_id, runs_remaining) "
         "VALUES ('t-0dd00001', ?, 'odd', 'p-0dd00001', 1)", (crypto.hash_secret("ODD-ROLE-TOKEN"),))
    if role is not _MISSING:
        _sql("UPDATE tokens SET role = ?", (role,))


@pytest.mark.parametrize("role", ["Admin", "ADMIN", " admin", "admin ", "superuser", "", _MISSING],
                         ids=["Admin", "ADMIN", "lead-space", "trail-space", "superuser", "empty", "missing"])
def test_only_the_exact_admin_role_opens_admin_routes(role):
    _odd_token(role)
    ident = deps.require_auth("Bearer ODD-ROLE-TOKEN")
    assert ident["role"] == ("user" if role is _MISSING else role)          # what is on disk, never upgraded
    assert _status(lambda: deps.require_admin(ident)) == 403
    assert not registry.owns({"owner": "p-someone"}, ident)                 # and no admin reach over runs either


@pytest.mark.parametrize("role", ["", None, _MISSING], ids=["empty", "null", "missing"])
def test_an_imported_token_without_a_role_is_a_plain_user(role):
    """Catches the import giving a token whose role is blank or absent anything above "user"."""
    old = _old_files()
    old["tokens"][0].pop("role")
    if role is not _MISSING:
        old["tokens"][0]["role"] = role
    _write_old_files(old)
    ident = deps.require_auth("Bearer OLD-RAW-TOKEN-ONE")
    assert ident["role"] == "user" and _status(lambda: deps.require_admin(ident)) == 403


def test_every_identity_is_a_fresh_dict_so_one_request_cannot_poison_the_next():
    first = deps.require_auth("Bearer admin-secret")
    first.update(role="user", profile_id="p-hijacked")                      # a route that mutates what it was handed
    assert deps.require_auth("Bearer admin-secret")["profile_id"] == store.ADMIN_PROFILE_ID
    tok = _user("fresh")
    mine = deps.require_auth(f"Bearer {tok['token']}")
    mine["role"] = "admin"
    assert deps.require_auth(f"Bearer {tok['token']}")["role"] == "user"
    assert _tokens()[0]["role"] == "user"                                   # and nothing reached the disk


# --- top-ups beside signups ----------------------------------------------------
def test_rejecting_a_topup_grants_nothing_and_frees_the_token_to_ask_again():
    ident = store.identity_of(_user("rita"))
    first = store.create_topup_request(ident)
    store.reject_request(first["id"])
    assert _tokens()[0]["runs_remaining"] == 2                              # a rejection grants nothing
    second = store.create_topup_request(ident)
    assert second["id"] != first["id"] and (second["kind"], second["token_id"]) == ("topup", ident["token_id"])


def test_a_rejected_topup_keeps_the_account_it_was_for():
    tok = _user("una")
    req = store.create_topup_request(store.identity_of(tok))
    assert store.reject_request(req["id"])["token_id"] == tok["id"]


def test_a_topup_approval_racing_spends_loses_no_update():
    tok = _user("racer")                                                    # allowance 2
    req = store.create_topup_request(store.identity_of(tok))
    spent = []

    def act(what):
        if what == "approve":
            store.approve_request(req["id"])
        else:
            spent.append(store.consume_run(tok["id"]))

    _all_at_once(act, [("approve",), ("spend",), ("spend",)])
    assert spent == [True, True]                                            # 2 were there, whatever the order
    assert _tokens()[0]["runs_remaining"] == 2 - 2 + config.DEFAULT_RUN_ALLOWANCE


# --- the legacy backfill ----------------------------------------------------------
def test_a_legacy_backfill_under_load_makes_one_account():
    _user("bystander")
    (bystander,) = _tokens()
    _legacy_token("Old Timer", "LEGACY-RAW-TOKEN")
    got = []
    _all_at_once(lambda: got.append(store.resolve_token("LEGACY-RAW-TOKEN")["profile_id"]), [()] * 12)
    assert len(got) == 12 and len(set(got)) == 1
    by_id = {t["id"]: t for t in _tokens()}
    assert by_id["t-legacy01"]["profile_id"] == got[0]
    assert by_id[bystander["id"]] == bystander                              # field for field, token hash included
    assert sorted(p["identifier_norm"] for p in _profiles()) == ["bystander", "old timer"]


@pytest.mark.parametrize("name", ["admin", "Dr: Who", "ß" * 40], ids=["reserved", "colon", "casefolds-past-64"])
def test_a_legacy_token_whose_name_the_new_rule_refuses_still_resolves(name):
    _legacy_token(name, "LEGACY-ODD-NAME")
    ident = store.identity_of(store.resolve_token("LEGACY-ODD-NAME"))
    assert ident["role"] == "user" and re.fullmatch(r"p-[0-9a-f]{8}", ident["profile_id"])


# --- the audit line of each auth decision ----------------------------------------
def test_each_auth_decision_is_audited_once_with_its_actor_and_account():
    header = "Bearer admin-secret"
    admin = deps.require_auth(header)
    signup = auth_routes.request_access(auth_routes.AccessRequest(identifier="ana"))
    tok = auth_routes.approve(signup["id"], admin, authorization=header)
    ident = auth_routes.login(auth_routes.LoginRequest(token=tok["token"]))
    topup = auth_routes.request_more(auth_routes.TopupRequest(), ident)
    auth_routes.approve(topup["id"], admin, authorization=header)
    turned_down = auth_routes.request_access(auth_routes.AccessRequest(identifier="ben"))
    auth_routes.reject(turned_down["id"], admin, authorization=header)
    for call in (lambda: auth_routes.approve(signup["id"], admin, authorization=header),
                 lambda: auth_routes.reject(turned_down["id"], admin, authorization=header),
                 lambda: auth_routes.request_more(auth_routes.TopupRequest(note="n" * (store.MAX_NOTE + 1)), ident)):
        assert 400 <= _status(call) < 500                                   # a refused call is not a decision
    pid = tok["profile_id"]
    assert [(e["event"], e["actor"], e["profile_id"], e["fields"]) for e in _audit()] == [
        ("request_access", "anonymous", None, {"request_id": signup["id"]}),
        ("request_approved", "admin:@token", pid, {"request_id": signup["id"]}),
        ("login_ok", "account", pid, {}),
        ("request_more", "account", pid, {"request_id": topup["id"]}),
        ("request_approved", "admin:@token", pid, {"request_id": topup["id"]}),    # about the topped-up account
        ("request_access", "anonymous", None, {"request_id": turned_down["id"]}),
        ("request_rejected", "admin:@token", None, {"request_id": turned_down["id"]}),
    ]


# =============================================================================
# The clash matrix, completed (2026-10-14, Instruction-test.md §5.14)
# =============================================================================
# Two shared stores had no two-writer test: corrections.json (two live gate-4 closes
# at once) and accounts.db (an approve racing a reject of the same request).
def test_two_runs_closing_at_once_keep_both_runs_corrections(learning_dir, monkeypatch):
    """Catches a lost write on the file every live gate-4 edit appends to (audit #12)."""
    path = learning_dir / "document" / "corrections.json"
    other = _second_writer_during_first_write(
        monkeypatch, lambda: learning_store._append_json_list(path, {"before": "theirs", "after": "theirs, fixed"}))
    learning_store.save_correction("document", "mine", "mine, fixed", "gate 4 edit", extra={"run_id": "r1"})
    other.join(5)
    befores = [c["before"] for c in learning_store._read_json_list(path)]
    assert sorted(befores) == ["mine", "theirs"]


def test_an_approve_racing_a_reject_resolves_the_request_exactly_once():
    """Catches both decisions landing: a 'rejected' request holding a live token, or two answers recorded."""
    req = store.create_request("dana")
    outcomes = []

    def decide(fn):
        try:
            outcomes.append((fn.__name__, fn(req["id"])))
        except store.AuthError as exc:
            outcomes.append((fn.__name__, exc))

    _all_at_once(decide, [(store.approve_request,), (store.reject_request,)])
    won = [name for name, result in outcomes if not isinstance(result, Exception)]
    assert len(won) == 1 and len(outcomes) == 2
    (stored,) = [r for r in _requests() if r["id"] == req["id"]]
    tokens = [t for t in (_tokens() or []) if t.get("identifier") == "dana"]
    if won == ["approve_request"]:
        assert stored["status"] == "approved" and len(tokens) == 1 and stored["token_id"] == tokens[0]["id"]
    else:
        assert stored["status"] == "rejected" and tokens == [] and stored["token_id"] is None


# =============================================================================
# Parts 1 to 4 (2026-12-23), module level: which address a throttle counts
# (bug #148), what a run's trail keeps after its CV is erased, which planner
# cache files go with a run (backend/runs/erase.py, DEC-401), and whole-PDF
# leftovers of a killed upload.
# =============================================================================
import copy
import os
import time

from backend.runs import erase

_P14_LINE = "Cut Zanzibar ledger drift by 37 percent"      # stands for a line of the CV
_P14_T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()
_P14_HOUR, _P14_DAY = 3600, 86400


# --- #148: the address a client is counted under ------------------------------
@pytest.mark.parametrize("host, key", [
    ("203.0.113.7", "203.0.113.7"),                                     # an IPv4Address has no `ipv4_mapped`
    ("::ffff:203.0.113.7", "203.0.113.7"),                              # the same client on a dual-stack socket
    ("2001:db8:1:2:3::9", "2001:db8:1:2::/64"),
    ("2001:db8:1:2:ffff::1", "2001:db8:1:2::/64"),                      # rotating inside one's own /64 buys nothing
    ("2001:db8:1:3::9", "2001:db8:1:3::/64"),
    ("testclient", "testclient"),
    (None, "unknown"),
])
def test_p148_a_client_is_counted_under_one_address(host, key):
    """Catches a crash on plain IPv4 (#148), or one client counted under several keys."""
    assert throttle.ip_key(host) == key


# --- what an erased event keeps ------------------------------------------------
@pytest.mark.parametrize("event, kept", [
    ({"type": "cv_preview", "ts": "t", "node": "cv_link", "text": _P14_LINE},
     {"type": "cv_preview", "ts": "t", "node": "cv_link"}),
    ({"type": "node_done", "ts": "t", "node": "critic", "stub": False,
      "artifact": {"stage": "verifier", "fit_report": {"overall_fit": 0.4}, "critique": {"notes": _P14_LINE}, "new_key": _P14_LINE}},
     {"type": "node_done", "ts": "t", "node": "critic", "stub": False,
      "artifact": {"stage": "verifier", "fit_report": {"overall_fit": 0.4}, "critique": None, "new_key": None}}),
    ({"type": "node_done", "ts": "t", "node": "critic", "artifact": _P14_LINE},
     {"type": "node_done", "ts": "t", "node": "critic", "artifact": None}),
    ({"type": "node_done", "ts": "t", "node": "cv_link", "unchanged": True},
     {"type": "node_done", "ts": "t", "node": "cv_link", "unchanged": True}),
    ({"type": "document_edited", "ts": "t", "artifact": {"document": {"content": _P14_LINE}}},
     {"type": "document_edited", "ts": "t", "artifact": {"document": None}}),
    ({"type": "gate_wait", "ts": "t", "gate": "gate4_document", "node": "verifier", "revision": 1,
      "changes": [{"before": _P14_LINE}], "standing_verdict": {"reason": _P14_LINE}, "new_key": _P14_LINE},
     {"type": "gate_wait", "ts": "t", "gate": "gate4_document", "node": "verifier", "revision": 1,
      "changes": [], "standing_verdict": {}}),
    ({"type": "gate_done", "ts": "t", "gate": "gate4_document", "decision": "reject", "feedback": _P14_LINE, "honoured": False},
     {"type": "gate_done", "ts": "t", "gate": "gate4_document", "decision": "reject", "feedback": "", "honoured": False}),
    ({"type": "gate_done", "ts": "t", "gate": "gate3_fit", "decision": "reject", "feedback": "the fit is too low"},
     {"type": "gate_done", "ts": "t", "gate": "gate3_fit", "decision": "reject", "feedback": "the fit is too low"}),
    ({"type": "run_error", "ts": "t", "error": f"ValueError: {_P14_LINE}", "final_error": f"KeyError: {_P14_LINE}", "message": "A step failed."},
     {"type": "run_error", "ts": "t", "error": "ValueError", "final_error": "KeyError", "message": "A step failed."}),
], ids=["unknown-type", "unknown-artifact-key", "artifact-not-a-dict", "no-artifact", "document-edited",
        "final-review", "final-feedback", "earlier-feedback", "old-raw-error"])
def test_p4_an_erased_event_keeps_only_what_is_known_to_be_safe(event, kept):
    """Catches a new event or field that passes CV text through because nobody listed it."""
    given = copy.deepcopy(event)
    assert erase.erased_event(event) == kept
    assert event == given                                               # a live stream may be sending this very dict


# --- which planner cache files go with a run -------------------------------------
def _p14_ev(type_, seconds, **fields):
    return {"type": type_, "ts": datetime.fromtimestamp(_P14_T0 + seconds, timezone.utc).isoformat(), **fields}


def _p14_cache(**written):
    """Planner cache files, each last written this many seconds after the run began."""
    config.PLAN_CACHE_DIR.mkdir(parents=True)
    for name, seconds in written.items():
        path = config.PLAN_CACHE_DIR / f"{name}.json"
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (_P14_T0 + seconds, _P14_T0 + seconds))


def _p14_left():
    return {p.stem for p in config.PLAN_CACHE_DIR.iterdir()}


def _p14_snapshots(*keys):
    """One review snapshot per planner key, in the order they were written."""
    for i, key in enumerate(keys):
        write_json(config.BASE_DIR / "logs" / "r1" / f"20261201T09000{i}.000000Z-000{i}_gate4_document.json",
                   {"run_id": "r1", "document_plan_key": key})


def test_p4_a_run_that_failed_in_the_writer_loses_the_plan_written_in_that_step():
    """Catches a plan no event names left behind, or the whole cache emptied to get it."""
    _p14_cache(inside=75, hour_before=60 - _P14_HOUR, later=300)
    erase._drop_plans("r1", [_p14_ev("node_start", 60, node="document"), _p14_ev("run_error", 90, node="document")])
    assert _p14_left() == {"hour_before", "later"}


def test_p4_a_finished_writer_step_takes_only_the_plan_it_names():
    """Catches a search by time where the event already names the file: other runs' plans would go."""
    _p14_cache(**{"a" * 16: 75, "b" * 16: 75})
    erase._drop_plans("r1", [_p14_ev("node_start", 60, node="document"),
                             _p14_ev("node_done", 90, node="document", artifact={"document_plan_key": "a" * 16})])
    assert _p14_left() == {"b" * 16}


@pytest.mark.parametrize("gate, left", [
    ("gate1_requirements", {"other"}), ("gate2_evidence", {"other"}), ("gate3_fit", set())])
def test_p4_a_run_parked_ten_days_before_the_writer_empties_no_ones_cache(gate, left):
    """Catches a run stopped after days at an early review deleting every plan cached meanwhile."""
    _p14_cache(other=5 * _P14_DAY)
    erase._drop_plans("r1", [_p14_ev("gate_wait", 0, gate=gate), _p14_ev("run_stopped", 10 * _P14_DAY)])
    assert _p14_left() == left                                          # after gate 3 the writer may have run


def test_p4_a_run_that_died_mid_step_takes_only_the_first_hours_plans():
    """Catches the gap up to a stop ten days later being read as ten days of work."""
    _p14_cache(first_hour=_P14_HOUR // 2, second_hour=2 * _P14_HOUR, days_later=5 * _P14_DAY)
    erase._drop_plans("r1", [_p14_ev("node_start", 0, node="cv_link"), _p14_ev("run_stopped", 10 * _P14_DAY)])
    assert _p14_left() == {"second_hour", "days_later"}


def test_p4_steps_missing_from_the_trail_after_a_restart_still_lose_their_plan():
    """Catches a trail that jumps from one review to the next hiding the writer's plan between them."""
    _p14_snapshots("a" * 16)
    _p14_cache(**{"a" * 16: -2 * _P14_HOUR}, in_the_gap=300, other=-2 * _P14_HOUR)
    erase._drop_plans("r1", [_p14_ev("gate_done", 0, gate="gate3_fit", decision="approve"),
                             _p14_ev("gate_wait", 600, gate="gate4_document")])
    assert _p14_left() == {"other"}                                     # one by the snapshot's key, one by its time


def test_p4_a_snapshot_that_vanishes_while_it_is_read_is_no_error(monkeypatch):
    """Catches another delete at the same moment failing this one, or ending it before the next snapshot."""
    _p14_snapshots("a" * 16, "b" * 16)
    _p14_cache(**{"b" * 16: 0})
    listed = erase._snapshots

    def racing(run_id):
        paths = listed(run_id)
        paths[0].unlink()                                               # listed, then removed by the other delete
        return paths

    monkeypatch.setattr(erase, "_snapshots", racing)
    erase._drop_plans("r1", [])
    assert _p14_left() == set()


def test_p4_a_planner_key_that_is_a_path_deletes_nothing(tmp_path):
    """Catches a crafted or damaged key in a log deleting a file outside the cache."""
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    _p14_cache(other=0)
    _p14_snapshots("../outside")
    erase._drop_plans("r1", [_p14_ev("node_done", 0, node="document", artifact={"document_plan_key": "../outside"})])
    assert outside.exists() and _p14_left() == {"other"}


# --- leftovers of a killed upload --------------------------------------------------
def test_p4_deleting_a_cv_sweeps_old_upload_leftovers_but_not_one_in_progress():
    """Catches a whole copy of the PDF outliving its delete, or another tab's upload losing its file."""
    folder = config.CV_UPLOADS_DIR / "p-a" / "cv"
    folder.mkdir(parents=True)
    for name in ("cv1.pdf", ".tmp-old.pdf", ".tmp-new.pdf"):
        (folder / name).write_bytes(b"%PDF-1.4 for tests")
    an_hour_ago = time.time() - _P14_HOUR
    os.utime(folder / ".tmp-old.pdf", (an_hour_ago, an_hour_ago))
    write_json(folder / "index.json", {"current_id": "cv1", "cvs": {"cv1": {
        "id": "cv1", "filename": "cv.pdf", "size_bytes": 18, "pages": 1, "uploaded_at": "2026-12-01T09:00:00+00:00",
        "stored_name": "cv1.pdf", "status": "confirmed"}}})
    assert cv_store.delete("p-a", "cv1") is True
    assert {p.name for p in folder.iterdir()} == {".tmp-new.pdf", "index.json"}


# =============================================================================
# Deleting an account (DEC-402), the parts below HTTP: the sign-in rows
# (store.delete_account, account_ids), the log rewrite (logplane.forget), the
# vector and planner clean-up (_drop_vectors, erase._drop_plans) and the guards.
# No test here runs a whole delete: this file does not fake the vector store.
# The whole delete is tested in test_backend_api.py.
# =============================================================================
import os
from datetime import timedelta

from backend.runs import erase


# --- the sign-in rows ----------------------------------------------------------
def _p5_signed_in(name: str, monkeypatch) -> dict:
    """An account with a password, a session, a saved state and a waiting top-up: its token record."""
    monkeypatch.setattr(crypto, "PASSWORD_ITERATIONS", 1000)             # stored in each hash; the real check still runs
    token = _user(name)
    pid = token["profile_id"]
    user_accounts.set_password(pid, "p5-right-password")
    user_accounts.create_session(pid, user_accounts.password_hash(pid))
    user_accounts.put_state(pid, {"tab": name})
    store.create_topup_request(store.identity_of(store.resolve_token(token["token"])), f"note of {name}")
    return token


_P5_TABLES = ("profiles", "tokens", "requests", "user_credentials", "user_sessions", "user_state")


def _p5_rows() -> dict:
    return {table: _rows(table) for table in _P5_TABLES}


def test_p5_account_rows_all_go_in_one_step_and_the_others_stay(monkeypatch):
    """Catches a table left out of the delete, or a delete that is not limited to one account."""
    alice, bob = _p5_signed_in("alice", monkeypatch), _p5_signed_in("bob", monkeypatch)
    before = _p5_rows()
    assert {table: len(rows) for table, rows in before.items()} == {**dict.fromkeys(_P5_TABLES, 2), "requests": 4}
    seen = []
    store.delete_account(alice["profile_id"], before_commit=lambda: seen.append(_p5_rows()))
    after = _p5_rows()
    assert seen == [after]                                               # the last thing before the commit, and only once
    ids = (alice["profile_id"], alice["id"])
    assert after == {table: [r for r in rows if not any(i in r.values() for i in ids)] for table, rows in before.items()}
    assert {table: len(rows) for table, rows in after.items()} == {**dict.fromkeys(_P5_TABLES, 1), "requests": 2}
    assert store.resolve_token(bob["token"])["profile_id"] == bob["profile_id"]


def test_p5_account_rows_all_stay_when_the_last_step_raises(monkeypatch):
    """Catches rows deleted with no account_deleted line on disk."""
    alice = _p5_signed_in("alice", monkeypatch)
    before = _p5_rows()

    def no_line():
        assert _rows("profiles") == []                                   # they are gone inside the transaction
        raise OSError("disk full")

    with pytest.raises(OSError):
        store.delete_account(alice["profile_id"], before_commit=no_line)
    assert _p5_rows() == before


def test_p5_account_rows_of_an_unknown_id_is_not_found_and_writes_no_line():
    """Catches an account_deleted line for an account that never existed."""
    _user("alice")
    called = []
    with pytest.raises(store.NotFound):
        store.delete_account("p-00000000", before_commit=lambda: called.append(1))
    assert called == [] and len(_profiles()) == len(_tokens()) == 1


def test_p5_account_ids_name_its_tokens_and_its_own_requests_only():
    """Catches a waiting sign-up under the same name, or another account's request, counted as this account's."""
    alice, bob = _user("alice"), _user("bob")
    topup = store.create_topup_request(store.identity_of(store.resolve_token(alice["token"])))
    rejected = store.create_request("ALICE")
    store.reject_request(rejected["id"])
    waiting = store.create_request("Alice")
    _legacy_token(" ALICE ", "LEGACY-ALICE")
    _legacy_token("carol", "LEGACY-CAROL", token_id="t-legacy02")
    owners, requests = store.account_ids(alice["profile_id"])
    assert owners == {alice["profile_id"], alice["id"], "t-legacy01"}
    assert {r["id"] for r in _requests()} - requests == {waiting["id"], bob["request_id"]}
    assert requests >= {alice["request_id"], topup["id"], rejected["id"]}


def test_p5_account_deleted_under_a_legacy_token_in_flight_does_not_come_back():
    """Catches a request that read the old token just before the delete making a new account under that name."""
    _legacy_token("alice", "LEGACY-ALICE")
    _legacy_token("carol", "LEGACY-CAROL", token_id="t-legacy02")
    with pytest.MonkeyPatch.context() as patch:
        # Between the read of the token and its link to an account.
        patch.setattr(store, "_touch", lambda token_id, last: _sql("DELETE FROM tokens WHERE id = ?", (token_id,)))
        assert store.check_token("LEGACY-ALICE") == (None, "unknown")
    assert _profiles() == [] and [t["id"] for t in _tokens()] == ["t-legacy02"]


def test_p5_closing_account_cannot_queue_a_topup_it_was_signed_in_for():
    """Catches a request row, and the name in it, written after the delete collected the account's requests."""
    alice, bob = (store.identity_of(store.resolve_token(_user(name)["token"])) for name in ("alice", "bob"))
    before = _requests()
    assert user_accounts.begin_closing(alice["profile_id"])
    with pytest.raises(store.AuthError, match=re.escape(user_accounts.CLOSING)):
        store.create_topup_request(alice)
    assert _requests() == before
    assert store.create_topup_request(bob)["kind"] == "topup"


# --- which ids a delete accepts --------------------------------------------------
@pytest.mark.parametrize("bad", ["", None, "../x", "p-../../x", "p-__admin__", "p-0000000", "p-0000000G", "p-00000000\n"])
def test_p5_account_delete_refuses_an_id_no_account_can_have(monkeypatch, bad):
    """Catches a crafted id, or the admin's own, reaching the code that deletes folders by name."""
    reached = []
    monkeypatch.setattr(account_delete, "_erase_content", reached.append)
    monkeypatch.setattr(registry, "end_all_for", lambda owner, wait: reached.append(owner) or True)
    with pytest.raises(store.NotFound):
        account_delete.delete_account(bad, "admin:@token")
    assert reached == [] and not user_accounts.is_closing(bad)


def test_p5_account_delete_of_an_unknown_account_touches_nothing_and_lifts_its_mark(monkeypatch):
    """Catches a mark left on an id that was never deleted: a second try would answer 409 for ever."""
    reached = []
    monkeypatch.setattr(account_delete, "_erase_content", reached.append)
    for _ in range(2):
        with pytest.raises(store.NotFound):
            account_delete.delete_account("p-00000000", "admin:@token")
    assert reached == [] and not user_accounts.is_closing("p-00000000")


# --- the log rewrite ---------------------------------------------------------------
def _p5_log_events(kind: str) -> list[str]:
    path = logplane.LOG_DIR / f"{kind}.jsonl"
    return [json.loads(line)["event"] for line in path.read_text(encoding="utf-8").splitlines()]


def test_p5_forget_finds_lines_by_account_token_run_and_request():
    """Catches a line that names the account only through its token, its run or its sign-up being left."""
    for kind, event, extra in (
            ("audit", "by_account", {"profile_id": "p-a"}), ("audit", "by_token", {"profile_id": "t-a"}),
            ("run", "by_run", {"run_id": "run-a"}), ("audit", "by_request", {"fields": {"request_id": "req-a"}}),
            ("audit", "other_account", {"profile_id": "p-b", "fields": {"request_id": "req-b"}}),
            ("run", "other_run", {"run_id": "run-b"}), ("audit", "nobody", {}),
            ("audit", "account_deleted", {"profile_id": "p-a"}), ("audit", "account_deleted", {"profile_id": "p-b"})):
        logplane.write(kind, event=event, actor="account", **extra)
    logplane.forget({"p-a", "t-a"}, {"run-a"}, {"req-a"})
    assert _p5_log_events("run") == ["other_run"]
    assert _p5_log_events("audit") == ["other_account", "nobody", "account_deleted", "account_deleted"]
    logplane.forget({"p-a", "t-a"}, {"run-a"}, {"req-a"}, keep_deleted=False)   # a first try left hers
    assert [e["profile_id"] for e in _audit()] == ["p-b", None, "p-b"]


@pytest.mark.parametrize("owners", [set(), {""}, {"p-a", None}], ids=["none", "empty", "one-missing"])
def test_p5_forget_refuses_a_missing_id(owners):
    """Catches a missing id matching every line that names no account."""
    logplane.write("audit", event="nobody", actor="anonymous")
    logplane.write("audit", event="hers", actor="account", profile_id="p-a")
    with pytest.raises(ValueError):
        logplane.forget(owners)
    assert _p5_log_events("audit") == ["nobody", "hers"]


def test_p5_forget_that_cannot_replace_the_file_keeps_the_old_one(monkeypatch):
    """Catches a full disk losing every account's log, or leaving a copy of the deleted lines beside it."""
    for pid in ("p-a", "p-b"):
        logplane.write("audit", event="login_ok", actor="account", profile_id=pid)
    before = (logplane.LOG_DIR / "audit.jsonl").read_bytes()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(logplane.os, "replace", _crash)
        with pytest.raises(OSError):
            logplane.forget({"p-a"})
    assert (logplane.LOG_DIR / "audit.jsonl").read_bytes() == before
    assert [p.name for p in logplane.LOG_DIR.iterdir() if p.suffix == ".tmp"] == []


# --- vectors -------------------------------------------------------------------------
def _p5_vector_store(monkeypatch, errors: dict) -> list:
    """The process's vector store replaced by a recorder; `errors`: collection -> what its delete raises."""
    calls = []

    def delete(collection, ids):
        calls.append((collection, list(ids)))
        if collection in errors:
            raise errors[collection]

    monkeypatch.setattr(backend_vectorstore, "_store", SimpleNamespace(delete=delete))
    return calls


def test_p5_drop_vectors_clears_the_rebuild_copies_and_the_live_index_last(monkeypatch):
    """Catches a copy left out (a rebuild would bring the vector back) or one that is not there stopping the delete."""
    from chromadb.errors import NotFoundError
    from vectordb.store import CollectionNotFound

    calls = _p5_vector_store(monkeypatch, {"profile__staging": CollectionNotFound("not built"),
                                           "profile__old": NotFoundError("dropped by a rebuild meanwhile")})
    profile_routes._drop_vectors(["skill:a", "gap_answer:b"])
    assert [name for name, _ in calls][-1] == "profile"
    assert sorted(name for name, _ in calls) == ["profile", "profile__old", "profile__staging"]
    assert all(ids == ["skill:a", "gap_answer:b"] for _, ids in calls)


def test_p5_drop_vectors_raises_when_the_live_index_vanishes_under_it(monkeypatch):
    """Catches a live index swapped away mid-delete being read as nothing left to remove."""
    from chromadb.errors import NotFoundError

    _p5_vector_store(monkeypatch, {"profile": NotFoundError("swapped away")})
    with pytest.raises(NotFoundError):
        profile_routes._drop_vectors(["skill:a"])


def test_p5_drop_vectors_stops_before_the_live_index_when_a_copy_fails(monkeypatch):
    """Catches any other failure on a copy being swallowed: the entry must stay whole for the next try."""
    calls = _p5_vector_store(monkeypatch, {"profile__staging": OSError("disk"), "profile__old": OSError("disk")})
    with pytest.raises(OSError):
        profile_routes._drop_vectors(["skill:a"])
    assert "profile" not in [name for name, _ in calls]


def test_p5_drop_vectors_with_nothing_to_drop_never_opens_the_store(monkeypatch):
    """Catches an account with no entries loading the embedding model to delete nothing."""
    opened = []
    monkeypatch.setattr(profile_routes, "get_vector_store", lambda: opened.append(1))
    profile_routes._drop_vectors([])
    assert opened == []


# --- saved CVs, runs in memory, snapshots ------------------------------------------------
def test_p5_drop_exports_never_leaves_the_outputs_folder(tmp_path):
    """Catches a damaged run record naming a file outside outputs/, which the delete would then remove."""
    outside, mine = tmp_path / "outside.txt", config.OUTPUTS_DIR / "t-old" / "cv.md"
    mine.parent.mkdir(parents=True)
    for path in (outside, mine):
        path.write_text("x", encoding="utf-8")
    account_delete._drop_exports({"events": [{"type": "run_done", "final": {
        "export": {"txt": "../outside.txt", "md": "t-old/cv.md"}}}]})
    assert outside.exists() and not mine.exists()                        # skipped, and the next one still goes


def test_p5_registry_forget_drops_one_accounts_runs_only(monkeypatch):
    """Catches a deleted account's run still served from memory, or another account's run dropped with it."""
    runs = {"r1": _run("r1", "p-a"), "r2": _run("r2", "p-b"), "r3": _run("r3", "p-a")}
    monkeypatch.setattr(registry, "_runs", dict(runs))
    monkeypatch.setattr(registry, "_active", {"p-a": runs["r3"], "p-b": runs["r2"]})
    monkeypatch.setattr(registry, "_seen", {("p-a", "request-1"): ("r1", 0.0), ("p-b", "request-1"): ("r2", 0.0)})
    registry.forget("p-a")
    assert list(registry._runs) == ["r2"] and list(registry._active) == ["p-b"]
    assert list(registry._seen) == [("p-b", "request-1")]


def test_p5_snapshot_that_vanishes_while_being_read_is_skipped(monkeypatch):
    """Catches another account's delete, running at the same time, failing this one."""
    folder = config.BASE_DIR / "logs" / "r1"
    write_json(folder / "2_gate4_document.json", {"profile_id": "p-a", "cv_path": "/srv/p-a/cv/x.pdf"})
    paths = [folder / "1_gate1_requirements.json", folder / "2_gate4_document.json"]   # the first was just removed
    monkeypatch.setattr(erase, "_snapshots", lambda run_id: paths)
    assert erase._snapshot_owners("r1") == {("p-a", "x")}


# --- the planner's cached answers -----------------------------------------------------------
_P5_T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _p5_event(kind: str, after: timedelta = timedelta(0), start: datetime = _P5_T0, **fields) -> dict:
    return {"type": kind, "ts": (start + after).isoformat(), **fields}


def _p5_cached(name: str, written: datetime) -> None:
    path = config.PLAN_CACHE_DIR / f"{name}.json"
    write_json(path, {})
    os.utime(path, (written.timestamp(), written.timestamp()))


def _p5_cache_left() -> list[str]:
    return sorted(p.stem for p in config.PLAN_CACHE_DIR.iterdir())


@pytest.mark.parametrize("gate, left", [("gate1_requirements", ["other"]), ("gate2_evidence", ["other"]),
                                        ("gate3_fit", [])])
def test_p5_drop_plans_for_a_run_parked_ten_days_then_stopped(gate, left):
    """Catches a run parked before the planner ever ran emptying every account's cache. After gate 3 an answer
    given late may be missing from the log, so there the whole gap goes."""
    _p5_cached("other", _P5_T0 + timedelta(days=5))
    erase._drop_plans("r1", [_p5_event("gate_wait", gate=gate), _p5_event("run_stopped", timedelta(days=10))])
    assert _p5_cache_left() == left


def test_p5_drop_plans_for_a_run_that_died_mid_step_and_was_stopped_ten_days_later():
    """Catches ten days of other runs' cached answers going with it, or its own answer staying."""
    for name, after in (("before", timedelta(hours=-1)), ("own", timedelta(minutes=30)),
                        ("later", timedelta(hours=3)), ("days", timedelta(days=5))):
        _p5_cached(name, _P5_T0 + after)
    erase._drop_plans("r1", [_p5_event("node_start", node="document"), _p5_event("run_stopped", timedelta(days=10))])
    assert _p5_cache_left() == ["before", "days", "later"]


def test_p5_drop_plans_takes_the_named_answers_of_a_finished_step_only(tmp_path):
    """Catches a finished run clearing files by time, a named key missed, or a crafted key leaving the folder."""
    write_json(tmp_path / "victim.json", {})
    write_json(config.BASE_DIR / "logs" / "r1" / "1_gate4_document.json", {"document_plan_key": "aaaaaaaaaaaa"})
    for name in ("aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"):
        _p5_cached(name, _P5_T0 + timedelta(seconds=5))
    erase._drop_plans("r1", [
        _p5_event("node_start", node="document"),
        _p5_event("node_done", timedelta(seconds=10), node="document", artifact={"document_plan_key": "bbbbbbbbbbbb"}),
        _p5_event("node_done", timedelta(seconds=20), node="critic", artifact={"document_plan_key": "../victim"}),
        _p5_event("run_done", timedelta(seconds=30))])
    assert _p5_cache_left() == ["cccccccccccc"] and (tmp_path / "victim.json").exists()


def test_p5_drop_runs_closes_the_trail_of_a_run_that_died_mid_step(monkeypatch):
    """Catches a run with no end event keeping its planner answer, or a parked one clearing the cache."""
    erased = []
    monkeypatch.setattr(erase, "erase_checkpoints", erased.append)       # the real one opens the graph's database
    died = datetime.now(timezone.utc) - timedelta(days=10)
    _p5_cached("own", died + timedelta(minutes=30))
    _p5_cached("other", died + timedelta(days=5))
    runs = {"dead": [{"events": [_p5_event("node_start", start=died, node="document")]}],
            "parked": [{"events": [_p5_event("gate_wait", start=died, gate="gate3_fit")]}]}
    for run_id in (*runs, "bobs"):
        write_json(config.RUNS_DIR / f"{run_id}.json", {"id": run_id})
    erase.drop_runs(runs)
    assert _p5_cache_left() == ["other"]
    assert erased == [["dead", "parked"]]
    assert [p.name for p in config.RUNS_DIR.glob("*.json")] == ["bobs.json"]


# =============================================================================
# User accounts, the admin console's store half, and runs allowed (2026-12-23):
# opening an accounts.db of every older version (DEC-405), the runs_allowed
# total beside runs_remaining, passwords and sessions that die with their token
# (DEC-265..270), second writers during a password hash, two throttle rules the
# user doors rely on (DEC-271), and the CLI's token list. No server.
# =============================================================================
from backend import admin_cli

_ACC_PW = "correct horse 1"
_ACC_DAY = "2026-09-01T00:00:00+00:00"
_ACC_PAST = "2020-01-01T00:00:00+00:00"
_ACC_FUTURE = "2099-01-01T00:00:00+00:00"


@pytest.fixture
def _acc_fast_kdf(monkeypatch):
    """Cheap password hashes. The dummy hash is made afresh too, or a cheap one would outlive the test."""
    monkeypatch.setattr(crypto, "PASSWORD_ITERATIONS", 1000)
    monkeypatch.setattr(crypto, "_DUMMY_HASH", None)


def _acc_password_account(name: str, password: str = _ACC_PW) -> dict:
    """A sign-up with a password, approved: {id, profile_id, ...}, no raw token."""
    return store.approve_request(store.register_password_request(name, password)["id"])


def _acc_session(name: str, password: str = _ACC_PW) -> str:
    opened, reason = store.user_login(name, password)
    assert reason is None
    return opened["session"]


def _acc_runs(token_id: str) -> tuple:
    (row,) = [t for t in _tokens() if t["id"] == token_id]
    return row["runs_remaining"], row["runs_allowed"]


def _acc_extra_token(profile_id: str, name: str, created: str, raw: str = "", runs: int = 1, **columns) -> str:
    """One more token row on an account, which no store call makes while another is live. Returns its id."""
    token_id = f"t-extra{len(_tokens()):03d}"
    with db.transaction() as conn:
        store._insert_token(conn, {"id": token_id, "token": raw or f"RAW-{token_id}", "identifier": name,
                                   "profile_id": profile_id, "role": "user", "runs_remaining": runs,
                                   "created": created, "request_id": None}, runs)
        for column, value in columns.items():
            conn.execute(f"UPDATE tokens SET {column} = ? WHERE id = ?", (value, token_id))
    return token_id


# --- opening an older accounts.db -------------------------------------------------
# Written out by hand, as those builds created them. (first version with it, statement)
_ACC_OLD_SCHEMA = [
    (1, "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"),
    (1, "CREATE TABLE profiles (profile_id TEXT PRIMARY KEY, identifier_norm TEXT NOT NULL UNIQUE, "
        "display TEXT NOT NULL DEFAULT '', created TEXT NOT NULL DEFAULT '')"),
    (1, "CREATE TABLE requests (id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'signup' "
        "CHECK (kind IN ('signup', 'topup')), identifier TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', "
        "status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')), "
        "created TEXT NOT NULL DEFAULT '', resolved TEXT, token_id TEXT)"),
    (3, "CREATE TABLE admins (username TEXT PRIMARY KEY, display TEXT NOT NULL DEFAULT '', pw_hash TEXT NOT NULL, "
        "created TEXT NOT NULL DEFAULT '', last_login TEXT, password_changed TEXT)"),
    (3, "CREATE TABLE admin_sessions (sid_hash TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES admins(username) "
        "ON DELETE CASCADE, created TEXT NOT NULL, expires_at TEXT NOT NULL, user_agent TEXT NOT NULL DEFAULT '')"),
    (4, "CREATE TABLE user_credentials (profile_id TEXT PRIMARY KEY REFERENCES profiles(profile_id) ON DELETE CASCADE, "
        "pw_hash TEXT NOT NULL, created TEXT NOT NULL DEFAULT '', last_login TEXT, password_changed TEXT)"),
    (4, "CREATE TABLE user_sessions (sid_hash TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(profile_id) "
        "ON DELETE CASCADE, created TEXT NOT NULL, expires_at TEXT NOT NULL, user_agent TEXT NOT NULL DEFAULT '')"),
    (4, "CREATE TABLE request_passwords (request_id TEXT PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE, "
        "pw_hash TEXT NOT NULL)"),
    (4, "CREATE TABLE user_state (profile_id TEXT PRIMARY KEY REFERENCES profiles(profile_id) ON DELETE CASCADE, "
        "state TEXT NOT NULL, updated TEXT NOT NULL)"),
]
_ACC_OLD_TOKENS = ("CREATE TABLE tokens (id TEXT PRIMARY KEY, {secret}, identifier TEXT NOT NULL, "
                   "profile_id TEXT REFERENCES profiles(profile_id), role TEXT NOT NULL DEFAULT 'user', "
                   "runs_remaining INTEGER, created TEXT NOT NULL DEFAULT '', request_id TEXT, last_used_at TEXT, "
                   "expires_at TEXT, revoked_at TEXT, revoked_by TEXT)")
_ACC_OLD_RAW = {"t-0000000a": "OLD-RAW-TOKEN-ANA", "t-0000000b": "OLD-RAW-TOKEN-BEN", "t-0000000c": "OLD-RAW-TOKEN-CYD"}


def _acc_old_rows(version: int) -> dict[str, list[dict]]:
    """Rows for every table that version had: a live, a revoked and a never-linked token; one row per later table."""
    tokens = [
        {"id": "t-0000000a", "identifier": "Ana", "profile_id": "p-0000000a", "role": "user", "runs_remaining": 1,
         "created": _ACC_DAY, "request_id": "r-1", "last_used_at": _ACC_DAY, "expires_at": None, "revoked_at": None,
         "revoked_by": None},
        {"id": "t-0000000b", "identifier": "Ben", "profile_id": "p-0000000b", "role": "user", "runs_remaining": 0,
         "created": _ACC_DAY, "request_id": None, "last_used_at": None, "expires_at": None, "revoked_at": _ACC_DAY,
         "revoked_by": "cli"},
        {"id": "t-0000000c", "identifier": "Cyd", "profile_id": None, "role": "user", "runs_remaining": None,
         "created": _ACC_DAY, "request_id": None, "last_used_at": None, "expires_at": _ACC_FUTURE, "revoked_at": None,
         "revoked_by": None},
    ]
    for row in tokens:
        raw = _ACC_OLD_RAW[row["id"]]
        row.update({"token": raw} if version == 1 else
                   {"token_hash": hashlib.sha256(raw.encode()).hexdigest(), "token_prefix": raw[:6]})
    rows = {
        "profiles": [{"profile_id": f"p-0000000{k}", "identifier_norm": name.lower(), "display": name, "created": _ACC_DAY}
                     for k, name in (("a", "Ana"), ("b", "Ben"))],
        "tokens": tokens,
        "requests": [{"id": "r-1", "kind": "signup", "identifier": "Ana", "note": "hi", "status": "approved",
                      "created": _ACC_DAY, "resolved": _ACC_DAY, "token_id": "t-0000000a"},
                     {"id": "r-2", "kind": "topup", "identifier": "Ana", "note": "", "status": "pending",
                      "created": _ACC_DAY, "resolved": None, "token_id": "t-0000000a"},
                     {"id": "r-3", "kind": "signup", "identifier": "Dee", "note": "", "status": "pending",
                      "created": _ACC_DAY, "resolved": None, "token_id": None}],
    }
    if version >= 3:
        rows["admins"] = [{"username": "boss", "display": "Boss", "pw_hash": crypto.hash_password(_ACC_PW),
                           "created": _ACC_DAY, "last_login": None, "password_changed": None}]
        rows["admin_sessions"] = [{"sid_hash": hashlib.sha256(b"OLD-ADMIN-SESSION").hexdigest(), "username": "boss",
                                   "created": _ACC_DAY, "expires_at": _ACC_FUTURE, "user_agent": "x"}]
    if version >= 4:
        rows["user_credentials"] = [{"profile_id": "p-0000000a", "pw_hash": crypto.hash_password(_ACC_PW),
                                     "created": _ACC_DAY, "last_login": None, "password_changed": None}]
        rows["user_sessions"] = [{"sid_hash": hashlib.sha256(b"us_OLD-SESSION").hexdigest(), "profile_id": "p-0000000a",
                                  "created": _ACC_DAY, "expires_at": _ACC_FUTURE, "user_agent": "x"}]
        rows["request_passwords"] = [{"request_id": "r-3", "pw_hash": crypto.hash_password(_ACC_PW)}]
        rows["user_state"] = [{"profile_id": "p-0000000a", "state": '{"tab":"runs"}', "updated": _ACC_DAY}]
    return rows


def _acc_old_db(version: int, rows: dict[str, list[dict]] | None = None, stamp: int | None = None) -> dict[str, list[dict]]:
    """accounts.db as that version's build left it, import done, with the old JSON files still beside it."""
    rows = rows or _acc_old_rows(version)
    db.db_path().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db.db_path(), isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        for since, statement in _ACC_OLD_SCHEMA:
            if since <= version:
                conn.execute(statement)
        conn.execute(_ACC_OLD_TOKENS.format(secret="token TEXT NOT NULL UNIQUE" if version == 1 else
                                            "token_hash TEXT NOT NULL UNIQUE, token_prefix TEXT NOT NULL DEFAULT ''"))
        conn.execute("INSERT INTO schema_meta VALUES ('schema_version', ?), ('json_imported', '{}')",
                     (str(stamp or version),))
        for table, table_rows in rows.items():
            for row in table_rows:
                conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                             tuple(row.values()))
    finally:
        conn.close()
    db.imported_flag_path().write_text("done\n", encoding="utf-8")
    write_json(config.KB_AUTH_DIR / "tokens.json", [{"id": "t-stale", "token": "STALE-JSON-TOKEN", "identifier": "Old"}])
    return rows


def _acc_as_on_disk() -> dict[str, tuple]:
    """Every table's definition and rows, read without the store (which would upgrade the file)."""
    conn = sqlite3.connect(db.db_path())
    try:
        tables = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
        return {name: (sql, conn.execute(f"SELECT * FROM {name}").fetchall()) for name, sql in tables}
    finally:
        conn.close()


@pytest.mark.parametrize("version", [2, 3, 4])
def test_acc_schema_an_older_database_opens_with_every_row_unchanged_and_runs_allowed_unknown(version, _acc_fast_kdf):
    """Catches an upgrade that drops or edits a row, guesses a run total, or imports the old JSON again (DEC-405)."""
    old = _acc_old_db(version)
    db.ensure_ready()
    for table, rows in old.items():
        expected = [{**r, "runs_allowed": None} for r in rows] if table == "tokens" else rows
        assert _rows(table) == expected, table
    later = {"admins", "admin_sessions", "user_credentials", "user_sessions", "request_passwords", "user_state"} - set(old)
    assert all(_rows(table) == [] for table in later)                       # the newer tables are there, and empty
    assert {r["key"]: r["value"] for r in _rows("schema_meta")} == \
        {"schema_version": str(db.SCHEMA_VERSION), "json_imported": "{}"}
    db._READY.discard(str(db.db_path()))                                    # the next server start
    db.ensure_ready()
    assert _rows("tokens") == [{**r, "runs_allowed": None} for r in old["tokens"]]


def test_acc_schema_every_kind_of_sign_in_survives_the_upgrade(_acc_fast_kdf):
    """Catches an upgrade after which a token, a password, a session or a waiting sign-up no longer works."""
    _acc_old_db(4)
    assert store.resolve_token(_ACC_OLD_RAW["t-0000000a"])["profile_id"] == "p-0000000a"
    assert store.check_token(_ACC_OLD_RAW["t-0000000b"]) == (None, "revoked")
    assert store.resolve_token("OLD-ADMIN-SESSION")["identifier"] == "boss"
    assert store.resolve_token("us_OLD-SESSION")["id"] == "t-0000000a"
    assert _acc_session("Ana").startswith("us_")
    assert user_accounts.get_state("p-0000000a")["state"] == {"tab": "runs"}
    dee = store.approve_request("r-3")                                      # queued before the upgrade
    assert dee["password_account"] is True and store.resolve_token(_acc_session("Dee"))["profile_id"] == dee["profile_id"]
    assert store.approve_request("r-2")["runs_remaining"] == 1 + config.DEFAULT_RUN_ALLOWANCE
    assert _acc_runs("t-0000000a") == (3, None)                             # still unknown after a top-up


def test_acc_schema_a_version_1_file_keeps_its_tokens_working_and_no_raw_token(_acc_fast_kdf):
    """Catches a raw token left in the upgraded file, or a hash that no longer matches the holder's copy."""
    old = _acc_old_db(1)
    raws = [r.encode() for r in _ACC_OLD_RAW.values()]
    assert all(raw in db.db_path().read_bytes() for raw in raws)            # the scan below can see them
    db.ensure_ready()
    assert _rows("tokens") == [
        {**{k: v for k, v in row.items() if k != "token"}, "token_hash": crypto.hash_secret(row["token"]),
         "token_prefix": row["token"][:6], "runs_allowed": None} for row in old["tokens"]]
    assert _requests() == old["requests"] and _profiles() == old["profiles"]
    left = b"".join(p.read_bytes() for p in config.KB_AUTH_DIR.glob(f"{db.DB_NAME}*"))
    assert not [raw for raw in raws if raw in left]
    assert store.resolve_token(_ACC_OLD_RAW["t-0000000a"])["id"] == "t-0000000a"
    assert store.resolve_token(_ACC_OLD_RAW["t-0000000c"])["profile_id"].startswith("p-")   # linked on its first use


def test_acc_schema_a_version_1_file_with_a_blank_token_is_refused_and_left_as_it_was():
    """Catches a half-done upgrade kept, or a refusal that prints the other raw tokens."""
    rows = _acc_old_rows(1)
    rows["tokens"][1]["token"] = ""
    _acc_old_db(1, rows)
    before = _acc_as_on_disk()
    with pytest.raises(db.AuthDbError, match="has no token value") as exc:
        store.list_requests()
    assert "OLD-RAW" not in str(exc.value)
    assert _acc_as_on_disk() == before


def test_acc_schema_a_file_from_a_newer_build_is_refused_and_left_as_it_was(_acc_fast_kdf):
    """Catches an older build opening a newer file and stamping its own version on it."""
    _acc_old_db(4, stamp=db.SCHEMA_VERSION + 1)
    before = _acc_as_on_disk()
    with pytest.raises(db.AuthDbError, match="newer build"):
        db.ensure_ready()
    assert _acc_as_on_disk() == before


def test_acc_schema_a_column_that_is_already_there_is_kept_whatever_the_version_says(_acc_fast_kdf):
    """Catches the column added by version number: a file one step ahead of its stamp would stop the boot."""
    _acc_old_db(4)
    conn = sqlite3.connect(db.db_path(), isolation_level=None)
    conn.execute("ALTER TABLE tokens ADD COLUMN runs_allowed INTEGER")
    conn.execute("UPDATE tokens SET runs_allowed = 7 WHERE id = 't-0000000a'")
    conn.close()
    db.ensure_ready()
    assert [t["runs_allowed"] for t in _tokens()] == [7, None, None]


# --- runs allowed (DEC-405) ---------------------------------------------------------
def test_acc_runs_allowed_starts_at_what_was_given_and_stays_out_of_every_other_reply(_acc_fast_kdf):
    """Catches a new token without its total, or the total leaking into a pinned identity or approval shape."""
    asked, with_password = _user("Ana"), _acc_password_account("Ben")
    issued = store.issue_token(identifier="Cyd", runs=5)
    assert [_acc_runs(t) for t in (asked["id"], with_password["id"], issued["token_id"])] == [(2, 2), (2, 2), (5, 5)]
    record = store.resolve_token(asked["token"])
    replies = [asked, with_password, issued, record, store.identity_of(record), store.reissue_token(asked["id"], by="t")]
    assert not [r for r in replies if "runs_allowed" in r]


def test_acc_runs_allowed_grows_with_a_topup_and_a_grant_and_unknown_stays_unknown():
    """Catches a top-up or grant that moves only one of the two numbers, or turns "unknown" into a false total."""
    known, unknown, bystander = _user("Ana"), _user("Ben"), _user("Cyd")
    _sql("UPDATE tokens SET runs_allowed = NULL WHERE id = ?", (unknown["id"],))
    for tok in (known, unknown):
        store.consume_run(tok["id"])
        store.approve_request(store.create_topup_request(store.identity_of(tok))["id"])
        store.grant_runs(tok["profile_id"], 5)
    assert _acc_runs(known["id"]) == (2 - 1 + 2 + 5, 2 + 2 + 5)             # a spend leaves the total alone
    assert _acc_runs(unknown["id"]) == (8, None)
    assert _acc_runs(bystander["id"]) == (2, 2)


def test_acc_a_refund_gives_the_run_back_without_counting_it_twice():
    """Catches a refund that raises the total for a run already in it, or a total below what is left."""
    tok, unknown, full = _user("Ana"), _user("Ben"), _user("Cyd")
    _sql("UPDATE tokens SET runs_allowed = NULL WHERE id = ?", (unknown["id"],))
    for t in (tok, unknown):
        store.consume_run(t["id"])
    assert [store.refund_run(t["id"]) for t in (tok, unknown, full)] == [tok["id"], unknown["id"], full["id"]]
    assert [_acc_runs(t["id"]) for t in (tok, unknown, full)] == [(2, 2), (2, None), (3, 3)]


def test_acc_a_reissue_moves_the_runs_and_the_total_and_a_late_refund_follows_them():
    """Catches the total left on the dead token, or a refund lost on it after a reissue (#145.9)."""
    tok, unknown = _user("Ana"), _user("Ben")
    _sql("UPDATE tokens SET runs_allowed = NULL WHERE id = ?", (unknown["id"],))
    store.consume_run(tok["id"])
    new, new_unknown = store.reissue_token(tok["id"], by="t"), store.reissue_token(unknown["id"], by="t")
    assert (_acc_runs(tok["id"]), _acc_runs(new["id"])) == ((0, None), (1, 2))
    assert (_acc_runs(unknown["id"]), _acc_runs(new_unknown["id"])) == ((0, None), (2, None))
    assert store.refund_run(tok["id"]) == new["id"]
    assert (_acc_runs(tok["id"]), _acc_runs(new["id"])) == ((0, None), (2, 2))


def test_acc_a_refund_onto_a_token_that_never_had_the_run_adds_to_its_total():
    """Catches "4 left of 3": the old token was revoked and a new one issued with its own runs (DEC-405)."""
    tok = _user("Ana")
    store.consume_run(tok["id"])
    store.revoke_token(tok["id"], by="t")
    issued = store.issue_token(profile_id=tok["profile_id"], runs=3)
    assert store.refund_run(tok["id"]) == issued["token_id"]
    assert _acc_runs(issued["token_id"]) == (4, 4) and _acc_runs(tok["id"]) == (1, 2)


def test_acc_a_refund_with_no_live_token_stays_on_the_row_it_came_from():
    """Catches a refund that vanishes, or lands on another account, when the account has no live token."""
    tok, other = _user("Ana"), _user("Ben")
    store.consume_run(tok["id"])
    store.revoke_token(tok["id"], by="t")
    assert store.refund_run(tok["id"]) == tok["id"]
    assert _acc_runs(tok["id"]) == (2, 2) and _acc_runs(other["id"]) == (2, 2)


def test_acc_the_cli_token_list_says_how_many_of_how_many_and_no_secret(capsys):
    """Catches the CLI printing "of None" for an unknown total, another account's tokens, or a token or its hash."""
    known, unknown = _user("Ana"), _user("Ben")
    _sql("UPDATE tokens SET runs_allowed = NULL WHERE id = ?", (unknown["id"],))
    store.consume_run(known["id"])
    assert admin_cli.main(["tokens"]) == 0
    out = capsys.readouterr().out
    lines = {line.split()[0]: line for line in out.splitlines()}
    assert set(lines) == {known["id"], unknown["id"]}
    assert "runs left 1 of 2  " in lines[known["id"]] and "runs left 2  " in lines[unknown["id"]]
    for secret in [known["token"], unknown["token"], *(t["token_hash"] for t in _tokens())]:
        assert secret not in out
    assert admin_cli.main(["tokens", known["profile_id"]]) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()] == [known["id"]]


# --- which token counts as live -------------------------------------------------------
@pytest.mark.parametrize("columns, status", [
    ({"revoked_at": _ACC_DAY, "expires_at": _ACC_PAST, "runs_remaining": 0}, "revoked"),
    ({"expires_at": _ACC_PAST, "runs_remaining": 0}, "expired"),
    ({"expires_at": "not a date"}, "expired"),                              # unreadable: refused, never immortal
    ({"runs_remaining": 0}, "used-up"),
    ({"runs_remaining": None}, "used-up"),
    ({"expires_at": _ACC_FUTURE}, "active"),
    ({"role": "admin", "runs_remaining": 0}, "active"),
], ids=["revoked-first", "then-expired", "bad-date", "none-left", "unknown-left", "live", "admin"])
def test_acc_a_token_has_one_status_and_the_worst_one_wins(columns, status):
    """Catches the order of the checks changing: a revoked token shown as only used up would look repairable."""
    row = {"id": "t-1", "role": "user", "runs_remaining": 2, "revoked_at": None, "expires_at": None, **columns}
    assert store.token_status(row) == status


def test_acc_a_password_session_spends_the_newest_live_token():
    """Catches a session tied to an old, revoked or expired token while a newer live one exists."""
    pid = _user("Ana")["profile_id"]
    _sql("UPDATE tokens SET created = ?", (_ACC_DAY,))
    older = _acc_extra_token(pid, "Ana", "2026-09-02T00:00:00+00:00")
    newest = _acc_extra_token(pid, "Ana", "2026-09-03T00:00:00+00:00", runs=0)   # used up is still live
    _acc_extra_token(pid, "Ana", "2026-09-04T00:00:00+00:00", expires_at=_ACC_PAST)
    _acc_extra_token(pid, "Ana", "2026-09-05T00:00:00+00:00", revoked_at=_ACC_DAY)
    other = _user("Ben")                                                    # newer still, but not hers
    assert store.token_for_profile(pid)["id"] == newest
    _sql("UPDATE tokens SET revoked_at = ? WHERE id = ?", (_ACC_DAY, newest))
    assert store.token_for_profile(pid)["id"] == older
    _sql("UPDATE tokens SET revoked_at = ? WHERE id != ?", (_ACC_DAY, other["id"]))
    assert store.token_for_profile(pid) is None and store.token_for_profile(None) is None


def test_acc_a_token_that_looks_like_a_session_id_still_signs_in():
    """Catches the us_ prefix deciding alone: one random token in many starts that way and would be locked out."""
    pid = _user("Ana")["profile_id"]
    token_id = _acc_extra_token(pid, "Ana", _ACC_DAY, raw="us_THIS-IS-A-TOKEN")
    record, reason = store.check_token("us_THIS-IS-A-TOKEN")
    assert (record["id"], reason) == (token_id, None) and "via" not in record
    assert store.check_token("us_NEITHER") == (None, "unknown")


@pytest.mark.parametrize("ends", [_ACC_PAST, "not a date"], ids=["past", "unreadable"])
def test_acc_an_expired_session_is_refused_and_its_row_removed(_acc_fast_kdf, ends):
    """Catches a session that never ends, or an expiry sweep that takes another session with it."""
    _acc_password_account("Ana")
    stale, live = _acc_session("Ana"), _acc_session("Ana")
    _sql("UPDATE user_sessions SET expires_at = ? WHERE sid_hash = ?", (ends, crypto.hash_secret(stale)))
    assert store.check_token(stale) == (None, "expired")
    assert [r["sid_hash"] for r in _rows("user_sessions")] == [crypto.hash_secret(live)]
    assert store.resolve_token(live)["via"] == "session"


def test_acc_a_session_is_dead_while_its_account_has_no_live_token(_acc_fast_kdf):
    """Catches a password session outliving the token that pays for it (DEC-265)."""
    account = _acc_password_account("Ana")
    session = _acc_session("Ana")
    _sql("UPDATE tokens SET expires_at = ? WHERE id = ?", (_ACC_PAST, account["id"]))
    assert store.check_token(session) == (None, "no_live_token")
    assert store.user_login("Ana", _ACC_PW) == (None, "no_live_token")
    assert len(_rows("user_sessions")) == 1                                 # refused, and no new one opened


@pytest.mark.parametrize("end", ["revoke_token", "reissue_token"])
def test_acc_ending_a_token_ends_that_accounts_password_and_every_session(_acc_fast_kdf, end):
    """Catches a password set with a leaked token surviving the admin's revoke or reissue (DEC-269)."""
    ana, ben = _acc_password_account("Ana"), _acc_password_account("Ben")
    hers = [_acc_session("Ana"), _acc_session("Ana")]
    his = _acc_session("Ben")
    assert getattr(store, end)(ana["id"], by="t")["had_password"] is True
    assert [r["profile_id"] for r in _rows("user_credentials")] == [ben["profile_id"]]
    assert [r["profile_id"] for r in _rows("user_sessions")] == [ben["profile_id"]]
    assert [store.resolve_token(s) for s in hers] == [None, None] and store.resolve_token(his)["id"] == ben["id"]
    assert store.user_login("Ana", _ACC_PW) == (None, "unknown")


def test_acc_revoking_a_token_not_linked_yet_still_ends_its_accounts_password(_acc_fast_kdf):
    """Catches the password rule skipping an imported token whose account link is still empty (DEC-283)."""
    _legacy_token("Jane", "LEGACY-FIRST", "t-legacy01")
    pid = store.resolve_token("LEGACY-FIRST")["profile_id"]                 # her account, made on first use
    _legacy_token("JANE", "LEGACY-SECOND", "t-legacy02")                    # hers too, never used since the import
    user_accounts.set_password(pid, _ACC_PW)
    record = store.revoke_token("t-legacy02", by="t")
    assert (record["profile_id"], record["had_password"]) == (pid, True)
    assert _rows("user_credentials") == [] and len(_profiles()) == 1
    assert store.resolve_token("LEGACY-FIRST")["id"] == "t-legacy01"        # only the named token died


# --- a second writer while a password is hashed ------------------------------------------
def _acc_during(monkeypatch, function: str, act) -> list:
    """Let `act` commit once, right after the first call of crypto.<function>: another request, during this one's hash."""
    real, fired = getattr(crypto, function), []

    def wrapped(*args):
        result = real(*args)
        if not fired:
            fired.append(function)
            act()
        return result

    monkeypatch.setattr(crypto, function, wrapped)
    return fired


def test_acc_a_reset_during_a_sign_in_leaves_no_session_for_the_old_password(_acc_fast_kdf, monkeypatch):
    """Catches a session opened on a password that was reset while it was being checked."""
    pid = _acc_password_account("Ana")["profile_id"]
    fired = _acc_during(monkeypatch, "check_password", lambda: user_accounts.set_password(pid, "the reset one 2"))
    assert store.user_login("Ana", _ACC_PW) == (None, "changed")
    assert fired and _rows("user_sessions") == []


def test_acc_a_reset_during_a_password_change_is_not_overwritten(_acc_fast_kdf, monkeypatch):
    """Catches the holder of the old password undoing the admin's reset."""
    pid = _acc_password_account("Ana")["profile_id"]
    fired = _acc_during(monkeypatch, "hash_password", lambda: user_accounts.set_password(pid, "the reset one 2"))
    with pytest.raises(user_accounts.AccountError, match="changed meanwhile"):
        user_accounts.change_password(pid, _ACC_PW, "the change 33")
    assert fired and crypto.verify_password("the reset one 2", user_accounts.password_hash(pid))


def test_acc_two_first_passwords_at_once_keep_only_the_one_that_landed(_acc_fast_kdf, monkeypatch):
    """Catches a second first-password silently replacing the first: a token may never change a password (DEC-270)."""
    tok = _user("Ana")
    fired = _acc_during(monkeypatch, "hash_password",
                        lambda: user_accounts.set_first_password(tok["profile_id"], "landed first 1", tok["id"]))
    with pytest.raises(user_accounts.AlreadySet):
        user_accounts.set_first_password(tok["profile_id"], "came second 2", tok["id"])
    assert fired and crypto.verify_password("landed first 1", user_accounts.password_hash(tok["profile_id"]))


# --- the console's writes, two at once ------------------------------------------------------
def test_acc_two_admins_issuing_one_new_name_make_one_account():
    """Catches two accounts, or two live tokens, for one name."""
    outcomes = []

    def issue(name):
        try:
            outcomes.append(store.issue_token(identifier=name, runs=1)["token_id"])
        except store.AuthError as exc:
            outcomes.append(str(exc))

    _all_at_once(issue, [("Ana",), ("ANA",), (" ana ",), ("Ana",)])
    won = [o for o in outcomes if o.startswith("t-")]
    assert len(outcomes) == 4 and len(won) == 1
    assert set(outcomes) - set(won) == {"An account already exists for that name."}
    assert [t["id"] for t in _tokens()] == won and len(_profiles()) == 1


def test_acc_grants_at_once_lose_no_run_and_stop_at_the_ceiling():
    """Catches a read-then-write grant: a lost update, or two grants both slipping under the ceiling."""
    tok = _user("Ana")
    _sql("UPDATE tokens SET runs_remaining = ?", (store.MAX_RUNS_BALANCE - 22,))
    outcomes = []

    def grant():
        try:
            outcomes.append(store.grant_runs(tok["profile_id"], 5)["ok"])
        except store.AuthError:
            outcomes.append(False)

    _all_at_once(grant, [()] * 8)
    assert (outcomes.count(True), outcomes.count(False)) == (4, 4)
    assert _acc_runs(tok["id"]) == (store.MAX_RUNS_BALANCE - 2, 2 + 20)


# --- the sign-in throttle: two rules of the user doors ----------------------------------------------------------
@pytest.fixture
def _acc_clock(monkeypatch):
    """The throttle's clock, moved by hand: _acc_clock[0] is now."""
    now = [1000.0]
    monkeypatch.setattr(throttle, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def test_acc_handing_a_try_back_keeps_the_time_of_a_later_guess(_acc_clock):
    """Catches a slow right password erasing the wait of a guess that came in while it was being checked."""
    door = throttle.Throttle("test_door", ip_per_min_blind=1000, ip_per_min_trusted=1000)
    door.begin("alice", "h")
    _acc_clock[0] = 1001
    slow = door.begin("alice", "h")
    _acc_clock[0] = 1003
    assert door.begin("alice", "h").allowed                                 # the guess, 2 s later
    door.succeeded(slow.ticket)
    refused = door.begin("alice", "h")
    assert (refused.allowed, refused.retry_after) == (False, 2)


def test_acc_a_door_without_names_counts_addresses_only(_acc_clock):
    """Catches an open form where everyone shares one empty name and waits for everyone else's tries."""
    door = throttle.Throttle("test_door", ip_per_min_blind=3, ip_per_min_trusted=3, ip_window_s=3600, by_name=False)
    assert [door.begin(None, "a").allowed for _ in range(4)] == [True, True, True, False]
    assert door.begin(None, "b").allowed
    assert not door._names
    _acc_clock[0] += 3600
    assert door.begin(None, "a").allowed


# --- the admin log's pages -------------------------------------------------------------
def test_acc_the_last_full_log_page_offers_no_next_page():
    """Catches a last page that is exactly full pointing at an empty one (DEC-281)."""
    _stamped([(f"2026-10-12T00:00:0{i}+00:00", "audit", "login_ok", "p-a") for i in range(4)])
    first = logplane.query("audit", limit=2)
    last = logplane.query("audit", limit=2, cursor=first["next_cursor"])
    assert len(first["entries"]) == len(last["entries"]) == 2
    assert first["next_cursor"] is not None and last["next_cursor"] is None


# =============================================================================
# Admin sign-in, the life of a credential, the sign-in throttle, stream tickets,
# the admin CLI's audit lines, and the CV/run bookkeeping behind the bug fixes
# (B3, B4, B6, B8, D1, D2, DEC-205..354). Store and module level: no server, no
# run is started. Clocks are replaced through the module's own name, and real
# password hashing runs at a cost a test suite can pay.
# =============================================================================
import sys
from datetime import timedelta

from backend import admin_cli
from backend.auth import admins
from backend.runs import worker

_RUN_PASSWORD = "first pass phrase"
_RUN_NEW_PASSWORD = "second pass phrase"
_RUN_PAST = "2026-01-01T00:00:00+00:00"


@pytest.fixture
def _run_fast_kdf(monkeypatch):
    """The real password code at 1000 rounds. The cached dummy hash is remade too, and put back after."""
    monkeypatch.setattr(crypto, "PASSWORD_ITERATIONS", 1000)
    monkeypatch.setattr(crypto, "_DUMMY_HASH", None)


def _run_clock(monkeypatch, module) -> SimpleNamespace:
    """A clock only `module` sees: its own name `time` is replaced, never the global time module."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def test_demo_limit_is_twenty_an_hour_per_account_and_reopens(monkeypatch):
    """Catches a wrong count, a wait too short to be enough, or a count that never clears (DEC-409)."""
    clock = _run_clock(monkeypatch, demo_limit)
    for _ in range(20):
        assert demo_limit.wait_seconds("p-a") == 0
        demo_limit.record("p-a")
    wait = demo_limit.wait_seconds("p-a")
    assert 3600 <= wait <= 3601 and demo_limit.wait_seconds("p-a") == wait   # asking never adds to it
    assert demo_limit.wait_seconds("p-b") == 0
    clock.now += wait
    assert demo_limit.wait_seconds("p-a") == 0 and demo_limit._starts == {}  # nothing is kept for an idle account


def _run_refusal(call) -> tuple[int, str]:
    with pytest.raises(HTTPException) as exc:
        call()
    return exc.value.status_code, exc.value.detail


def _run_topup(token: dict) -> dict:
    return store.create_topup_request(store.identity_of(store.resolve_token(token["token"])))


def _run_request(request_id: str) -> dict:
    return next(r for r in _requests() if r["id"] == request_id)


def _run_token(token_id: str) -> dict:
    return next(t for t in _tokens() if t["id"] == token_id)


# --- a token that was revoked or has expired (B3) ------------------------------
def test_token_life_a_dead_token_reads_like_an_unknown_one_and_only_the_audit_says_why():
    """Catches a refusal that tells the caller its token was revoked or expired, or an unreadable expiry that never ends."""
    revoked, expired, damaged, live = (_user(n) for n in ("ana", "ben", "cleo", "dan"))
    store.revoke_token(revoked["id"], by="cli")
    _sql("UPDATE tokens SET expires_at = ? WHERE id = ?", (_RUN_PAST, expired["id"]))
    _sql("UPDATE tokens SET expires_at = 'next week' WHERE id = ?", (damaged["id"],))
    raws = [revoked["token"], expired["token"], damaged["token"], "never-issued"]
    assert [store.check_token(raw) for raw in raws] == [
        (None, "revoked"), (None, "expired"), (None, "expired"), (None, "unknown")]
    assert {_run_refusal(lambda: deps.require_auth(f"Bearer {raw}")) for raw in raws} == {
        (401, "Invalid or missing access token")}
    assert {_run_refusal(lambda: auth_routes.login(auth_routes.LoginRequest(token=raw))) for raw in raws} == {
        (401, "That token is not valid")}
    assert [(e["event"], e["actor"], e["profile_id"], e["fields"]) for e in _audit()] == [
        ("login_failed", "anonymous", None, {"reason": r}) for r in ("revoked", "expired", "expired", "unknown")]
    assert store.check_token(live["token"])[0]["id"] == live["id"]


def test_token_life_a_dead_legacy_token_mints_no_account():
    """Catches the first-use backfill running before the revoked check: a dead token would create an account."""
    _legacy_token("old timer", "legacy-raw-value")
    _sql("UPDATE tokens SET revoked_at = ? WHERE id = 't-legacy01'", (_RUN_PAST,))
    assert store.check_token("legacy-raw-value") == (None, "revoked")
    assert _profiles() == [] and _run_token("t-legacy01")["profile_id"] is None


def test_token_life_last_used_moves_at_most_every_five_minutes():
    """Catches a database write on every request, or a last-used time that never moves again."""
    ana, ben = _user("ana"), _user("ben")
    store.check_token(ana["token"])
    first = _run_token(ana["id"])["last_used_at"]
    assert first and _run_token(ben["id"])["last_used_at"] is None           # only the token that was used
    store.check_token(ana["token"])
    assert _run_token(ana["id"])["last_used_at"] == first
    old = (datetime.now(timezone.utc) - timedelta(seconds=store.LAST_USED_RESOLUTION_SECONDS + 5)).isoformat()
    _sql("UPDATE tokens SET last_used_at = ? WHERE id = ?", (old, ana["id"]))
    store.check_token(ana["token"])
    assert _run_token(ana["id"])["last_used_at"] > old


def test_token_life_a_failed_last_used_write_never_blocks_the_sign_in(monkeypatch):
    """Catches bookkeeping on a busy database turning every request into an error."""
    ana = _user("ana")

    def busy():
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(db, "transaction", busy)
        assert store.check_token(ana["token"])[0]["id"] == ana["id"]
    assert _run_token(ana["id"])["last_used_at"] is None                     # the write really was refused


def test_token_life_a_second_revoke_is_refused_and_keeps_the_first_record():
    """Catches two revokes both reporting success, or the second one rewriting who did it."""
    ana, ben = _user("ana"), _user("ben")
    store.revoke_token(ana["id"], by="cli")
    before = _tokens()
    with pytest.raises(store.AuthError, match="already revoked"):
        store.revoke_token(ana["id"], by="someone else")
    with pytest.raises(store.NotFound):
        store.revoke_token("t-nobody", by="cli")
    with pytest.raises(store.AuthError, match="server's environment"):
        store.revoke_token(store.ADMIN_TOKEN_ID, by="cli")
    assert _tokens() == before and _run_token(ana["id"])["revoked_by"] == "cli"
    assert store.check_token(ben["token"])[0]["id"] == ben["id"]


@pytest.mark.parametrize("kill, advice", [
    (lambda t: store.revoke_token(t["id"], by="cli"), "Reissue it in Tokens"),
    (lambda t: _sql("UPDATE tokens SET expires_at = ? WHERE id = ?", (_RUN_PAST, t["id"])), "Issue it a new token in Tokens"),
], ids=["revoked", "expired"])
def test_token_life_a_topup_for_a_dead_token_waits_until_the_token_is_replaced(kill, advice):
    """Catches runs added to a token nobody can use while the request is marked approved."""
    ana, ben = _user("ana"), _user("ben")
    request = _run_topup(ana)
    kill(ana)
    with pytest.raises(store.AuthError, match=advice):
        store.approve_request(request["id"])
    assert _run_request(request["id"])["status"] == "pending"
    assert _run_token(ana["id"])["runs_remaining"] == 2                      # nothing added

    fresh = store.reissue_token(ana["id"], by="cli")
    assert fresh["profile_id"] == ana["profile_id"] and fresh["runs_remaining"] == 2
    assert _run_request(request["id"])["token_id"] == fresh["id"]            # the request followed the account
    store.approve_request(request["id"])
    assert _run_token(fresh["id"])["runs_remaining"] == 4
    assert _run_token(ana["id"])["runs_remaining"] == 0
    assert _run_token(ben["id"])["runs_remaining"] == 2


def test_token_life_a_token_already_replaced_is_neither_reissued_nor_topped_up():
    """Catches a second live token for one account, or runs put on the replaced one."""
    ana = _user("ana")
    fresh = store.reissue_token(ana["id"], by="cli")
    with pytest.raises(store.AuthError, match=f"already replaced.*{fresh['id']}"):
        store.reissue_token(ana["id"], by="cli")
    assert [t["id"] for t in _tokens() if t["revoked_at"] is None] == [fresh["id"]]
    _sql("INSERT INTO requests (id, kind, identifier, status, created, token_id) "
         "VALUES ('late0001', 'topup', 'ana', 'pending', ?, ?)", (_RUN_PAST, ana["id"]))
    with pytest.raises(store.AuthError, match=f"live token is {fresh['id']}. Reject this request"):
        store.approve_request("late0001")
    assert _run_request("late0001")["status"] == "pending" and _run_token(fresh["id"])["runs_remaining"] == 2


def test_token_life_a_refund_lands_on_the_token_the_account_can_use():
    """Catches a failed start giving its run back to a token that was replaced meanwhile (#145.9)."""
    ana, ben, cleo = _user("ana"), _user("ben"), _user("cleo")
    for token in (ana, ben, cleo):
        assert store.consume_run(token["id"])
    fresh = store.reissue_token(ana["id"], by="cli")
    store.revoke_token(ben["id"], by="cli")
    assert store.refund_run(ana["id"]) == fresh["id"]
    assert store.refund_run(ben["id"]) == ben["id"]                          # no live token: its own row keeps it
    assert store.refund_run(store.ADMIN_TOKEN_ID) is None
    assert {t["id"]: t["runs_remaining"] for t in _tokens()} == {ana["id"]: 0, fresh["id"]: 2, ben["id"]: 2, cleo["id"]: 1}


def test_request_queue_sign_ups_and_top_ups_never_block_each_other(monkeypatch):
    """Catches a flood of anonymous sign-ups stopping real accounts from asking for runs (#146.1)."""
    ana, ben, cleo = _user("ana"), _user("ben"), _user("cleo")
    monkeypatch.setattr(store, "MAX_PENDING", 2)
    monkeypatch.setattr(store, "MAX_PENDING_TOPUPS", 2)
    first = store.create_request("new one")
    store.create_request("new two")
    with pytest.raises(store.QueueFull):
        store.create_request("new three")
    _run_topup(ana)
    _run_topup(ben)
    with pytest.raises(store.AuthError, match="Too many requests"):
        _run_topup(cleo)
    store.reject_request(first["id"])
    assert store.create_request("new three")["status"] == "pending"          # top-ups are full, sign-ups are not


# --- password hashes and admin accounts (B4) -------------------------------------
@pytest.mark.parametrize("stored", [
    "", "garbage", "pbkdf2_sha256$1000$00", "md5$1000$00$00", "pbkdf2_sha256$many$00$00", "pbkdf2_sha256$0$00$00",
    "pbkdf2_sha256$1000$zz$00", f"pbkdf2_sha256${10 ** 12}$00$00", b"pbkdf2_sha256$1000$00$00",
], ids=["empty", "garbage", "three-parts", "other-algorithm", "rounds-not-a-number", "no-rounds", "bad-salt", "huge-rounds", "blob"])
def test_admin_sign_in_a_damaged_stored_hash_reads_as_a_wrong_password(monkeypatch, stored):
    """Catches a damaged row answering 500 (which singles it out), or pinning the server on a huge round count."""
    monkeypatch.setattr(crypto, "_derive", lambda *args: pytest.fail("a damaged hash reached the KDF"))
    assert crypto.check_password(_RUN_PASSWORD, stored) is False


def test_admin_sign_in_a_password_change_ends_that_admins_sessions_and_no_others(_run_fast_kdf):
    """Catches a stolen session living on after the password was changed, or the change signing every admin out."""
    admins.create_admin("Ann", _RUN_PASSWORD)
    admins.create_admin("ben", _RUN_PASSWORD)
    one, two, other = (admins.login(n, _RUN_PASSWORD)["session"] for n in ("ann", " ANN ", "ben"))
    assert not any(raw in repr(_rows("admin_sessions")) for raw in (one, two, other))    # stored as hashes only
    with pytest.raises(admins.WrongPassword):
        admins.change_password("ann", "not the password", _RUN_NEW_PASSWORD)
    with pytest.raises(admins.AdminError, match="must be different"):
        admins.change_password("ann", _RUN_PASSWORD, _RUN_PASSWORD)
    assert admins.resolve_session(one)[0]["username"] == "ann"               # a refused change ends nothing
    assert admins.change_password("ann", _RUN_PASSWORD, _RUN_NEW_PASSWORD) == 2
    assert [admins.resolve_session(raw)[1] for raw in (one, two, other)] == ["unknown", "unknown", None]
    assert admins.login("ann", _RUN_PASSWORD) is None
    assert admins.login("ann", _RUN_NEW_PASSWORD)["username"] == "ann"


def test_admin_sign_in_an_expired_session_is_refused_and_its_row_removed(_run_fast_kdf):
    """Catches a session that outlives its 12 hours, or an unreadable expiry read as 'never'."""
    admins.create_admin("ann", _RUN_PASSWORD)
    admins.create_admin("ben", _RUN_PASSWORD)
    past, damaged, live = (admins.login(n, _RUN_PASSWORD)["session"] for n in ("ann", "ann", "ben"))
    for raw, value in ((past, _RUN_PAST), (damaged, "soon")):
        _sql("UPDATE admin_sessions SET expires_at = ? WHERE sid_hash = ?", (value, crypto.hash_secret(raw)))
    assert store.check_token(past) == (None, "expired") and store.check_token(damaged) == (None, "expired")
    assert [r["username"] for r in _rows("admin_sessions")] == ["ben"]
    record, reason = store.check_token(live)
    assert (record["role"], record["identifier"], reason) == ("admin", "ben", None)


def _run_reset_during_the_check(monkeypatch) -> None:
    """The CLI resets ann's password right after her old one was found correct (the check runs outside any lock)."""
    real, done = crypto.check_password, []

    def check(password, stored):
        answer = real(password, stored)
        if not done:
            done.append(True)
            admins.set_password("ann", _RUN_NEW_PASSWORD)
        return answer

    monkeypatch.setattr(crypto, "check_password", check)


def test_admin_sign_in_a_reset_during_the_check_wins_over_the_old_password(_run_fast_kdf, monkeypatch):
    """Catches a fresh session for a password that was reset while it was being checked (DEC-217)."""
    admins.create_admin("ann", _RUN_PASSWORD)
    with monkeypatch.context() as m:
        _run_reset_during_the_check(m)
        assert admins.login("ann", _RUN_PASSWORD) is None
    assert _rows("admin_sessions") == []


def test_admin_sign_in_a_reset_during_a_password_change_is_not_overwritten(_run_fast_kdf, monkeypatch):
    """Catches a change that proved the OLD password replacing the one the reset just set."""
    admins.create_admin("ann", _RUN_PASSWORD)
    with monkeypatch.context() as m:
        _run_reset_during_the_check(m)
        with pytest.raises(admins.AdminError, match="changed meanwhile"):
            admins.change_password("ann", _RUN_PASSWORD, "third pass phrase")
    stored = _rows("admins")[0]["pw_hash"]
    assert crypto.check_password(_RUN_NEW_PASSWORD, stored) and not crypto.check_password("third pass phrase", stored)


def test_admin_sign_in_a_break_glass_look_alike_name_cannot_be_created(_run_fast_kdf):
    """Catches an admin called '@token' whose audit lines read like the server's own admin token."""
    admins.create_admin("ann", _RUN_PASSWORD)
    for name in ("@token", "＠token", "a:b", "ANN", "  "):
        with pytest.raises(admins.AdminError):
            admins.create_admin(name, _RUN_PASSWORD)
    assert [a["username"] for a in admins.list_admins()] == ["ann"]


@pytest.mark.parametrize("kind", ["admin", "user"])
def test_audit_logout_names_whoever_the_deleted_row_belonged_to_exactly_once(_run_fast_kdf, kind):
    """Catches a logout line for a session that was already gone, or none for an expired one (B8)."""
    if kind == "admin":
        admins.create_admin("ann", _RUN_PASSWORD)
        live, expired = (admins.login("ann", _RUN_PASSWORD)["session"] for _ in range(2))
        table, module, owner = "admin_sessions", admins, "ann"
    else:
        owner = _user("ana")["profile_id"]
        user_accounts.set_password(owner, _RUN_PASSWORD)
        stored = _rows("user_credentials")[0]["pw_hash"]
        live, expired = (user_accounts.create_session(owner, stored)["session"] for _ in range(2))
        table, module = "user_sessions", user_accounts
    _sql(f"UPDATE {table} SET expires_at = ? WHERE sid_hash = ?", (_RUN_PAST, crypto.hash_secret(expired)))
    assert [module.logout_named(raw) for raw in (live, live, expired, expired, None, "never-a-session")] == [
        owner, None, owner, None, None, None]
    assert _rows(table) == []


def test_audit_a_locked_session_is_logged_once_and_stays_locked_while_the_delete_fails(_run_fast_kdf, monkeypatch):
    """Catches two late guesses writing two 'locked' lines, or a failed delete handing out three new guesses."""
    admins.create_admin("ann", _RUN_PASSWORD)
    raw = admins.login("ann", _RUN_PASSWORD)["session"]
    key = crypto.hash_secret(raw)
    admin_auth._wrong_current[key] = admin_auth.MAX_WRONG_CURRENT

    def busy(_raw):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(admins, "logout", busy)
        admin_auth._end_locked_session(raw, "ann")
    assert admin_auth._wrong_current[key] == admin_auth.MAX_WRONG_CURRENT and _audit() == []
    admin_auth._end_locked_session(raw, "ann")
    admin_auth._end_locked_session(raw, "ann")                               # the second of two racing requests
    assert [(e["event"], e["actor"]) for e in _audit()] == [("admin_session_locked", "admin:ann")]
    assert admins.resolve_session(raw) == (None, "unknown") and key not in admin_auth._wrong_current


# --- the sign-in throttle ----------------------------------------------------------
def test_throttle_each_failure_doubles_that_names_wait_up_to_a_minute(monkeypatch):
    """Catches a guesser who is never slowed, a wait that grows past a minute, or one name slowing another."""
    clock, door, waits = _run_clock(monkeypatch, throttle), throttle.ADMIN_LOGIN, []
    for _ in range(9):
        assert door.begin("ann", "10.0.0.1").allowed
        refused = door.begin("ann", "10.0.0.1")
        assert not refused.allowed and refused.ticket is None
        waits.append(refused.retry_after)
        clock.now += refused.retry_after
    assert waits == [1, 2, 4, 8, 16, 32, 60, 60, 60]
    assert door.begin("ann", "10.0.0.1").allowed and door.begin("ben", "10.0.0.1").allowed


@pytest.mark.parametrize("spelling", ["ANN", "  ann ", "ＡＮＮ", " " * 255 + "ann"], ids=["case", "spaces", "full-width", "padding"])
def test_throttle_every_spelling_of_a_name_shares_one_wait(monkeypatch, spelling):
    """Catches a free guess per spelling: the account lookup folds them all to one name."""
    _run_clock(monkeypatch, throttle)
    assert throttle.ADMIN_LOGIN.begin("ann", "10.0.0.1").allowed
    assert not throttle.ADMIN_LOGIN.begin(spelling, "10.0.0.2").allowed


def test_throttle_a_right_password_neither_clears_nor_restarts_the_wait(monkeypatch):
    """Catches the owner's sign-in wiping a guesser's count, or making the owner wait for their next request."""
    clock, door = _run_clock(monkeypatch, throttle), throttle.ADMIN_LOGIN
    assert door.begin("ann", "10.0.0.1").allowed                             # one wrong guess
    clock.now += 1
    door.succeeded(door.begin("ann", "10.0.0.1").ticket)
    assert door.begin("ann", "10.0.0.1").allowed                             # no wait after a success; this one fails
    assert door.begin("ann", "10.0.0.1").retry_after == 2                    # the second failure: the first still counts


def test_throttle_with_real_addresses_five_failures_lock_that_pair_for_15_minutes(monkeypatch):
    """Catches a lock that hits the owner from another address, or one that never ends (THROTTLE_TRUST_IP on)."""
    monkeypatch.setattr(config, "THROTTLE_TRUST_IP", True, raising=False)
    clock, door = _run_clock(monkeypatch, throttle), throttle.ADMIN_LOGIN
    assert all(door.begin("ann", "10.0.0.1").allowed for _ in range(5))      # no delay before the lock
    refused = door.begin("ann", "10.0.0.1")
    assert (refused.allowed, refused.retry_after) == (False, throttle.WINDOW_S)
    assert door.begin("ann", "10.0.0.2").allowed and door.begin("ben", "10.0.0.1").allowed
    clock.now += throttle.WINDOW_S + 1
    assert door.begin("ann", "10.0.0.1").allowed and door.begin("ann", "10.0.0.1").allowed     # started over


def test_throttle_with_real_addresses_success_clears_the_pair_but_a_release_does_not(monkeypatch):
    """Catches an attempt that made no guess wiping the failures before it, or a success that wipes nothing."""
    monkeypatch.setattr(config, "THROTTLE_TRUST_IP", True, raising=False)
    _run_clock(monkeypatch, throttle)
    door = throttle.ADMIN_LOGIN
    for name, give_back, more in (("ann", door.succeeded, 5), ("ben", door.release, 1)):
        for _ in range(4):
            assert door.begin(name, "10.0.0.1").allowed
        give_back(door.begin(name, "10.0.0.1").ticket)
        assert all(door.begin(name, "10.0.0.1").allowed for _ in range(more)), name
        assert not door.begin(name, "10.0.0.1").allowed, name


def test_throttle_caps_one_address_even_with_a_fresh_name_each_time(monkeypatch):
    """Catches password spraying: one try per name never meets a per-name wait."""
    clock, door = _run_clock(monkeypatch, throttle), throttle.ADMIN_LOGIN
    assert all(door.begin(f"name {i}", "10.0.0.1").allowed for i in range(60))
    first, second = door.begin("name 60", "10.0.0.1"), door.begin("name 61", "10.0.0.1")
    assert (first.allowed, first.retry_after, first.audit) == (False, 60, {"route": "admin_login", "by": "ip", "count": 60})
    assert (second.allowed, second.audit) == (False, None)                   # one line per address per window
    assert door.begin("name 60", "10.0.0.2").allowed                         # the refused try was not counted on its name
    clock.now += throttle.IP_WINDOW_S
    assert door.begin("name 62", "10.0.0.1").allowed


def test_throttle_logs_one_line_per_name_per_window_without_the_name(monkeypatch):
    """Catches a log flooded by a retry loop, or one that keeps what was typed (often a password)."""
    clock, door, noted = _run_clock(monkeypatch, throttle), throttle.ADMIN_LOGIN, []
    start = clock.now
    while clock.now < start + throttle.WINDOW_S:                             # an attack that never pauses for long
        door.begin("typed secret", "10.0.0.1")
        refusals = [door.begin("typed secret", "10.0.0.1") for _ in range(3)]
        noted += [r.audit for r in refusals if r.audit]
        clock.now += refusals[-1].retry_after
    assert noted == [{"route": "admin_login", "by": "name", "count": 1}]
    assert "typed secret" not in repr(door._names)


@pytest.mark.parametrize("host, key", [
    (None, "unknown"), ("", "unknown"), ("10.0.0.7", "10.0.0.7"), ("::ffff:10.0.0.7", "10.0.0.7"),
    ("2001:db8::1", "2001:db8::/64"), ("2001:db8::ffff:1", "2001:db8::/64"), ("2001:db8:0:1::1", "2001:db8:0:1::/64"),
    ("testclient", "testclient"),
])
def test_throttle_counts_an_address_under_the_host_that_owns_it(host, key):
    """Catches one IPv6 host rotating through its own /64 for free, or a plain IPv4 address crashing the door (#148)."""
    assert throttle.ip_key(host) == key


# --- stream tickets (B6) ---------------------------------------------------------------
def test_stream_ticket_opens_its_own_run_once_and_within_a_minute(monkeypatch):
    """Catches a ticket copied out of an access log still opening a stream."""
    clock = _run_clock(monkeypatch, tickets)
    raw, ttl = tickets.mint("credential-a", "run-1")
    assert ttl == 60 and "credential-a" not in raw
    assert raw not in tickets._tickets and crypto.hash_secret(raw) in tickets._tickets        # kept as a hash only
    assert [tickets.redeem(raw, "run-1") for _ in range(2)] == ["credential-a", None]
    elsewhere, _ = tickets.mint("credential-a", "run-1")
    assert [tickets.redeem(elsewhere, run) for run in ("run-2", "run-1")] == [None, None]     # a wrong run burns it
    late, _ = tickets.mint("credential-a", "run-1")
    clock.now += 60
    assert tickets.redeem(late, "run-1") is None
    in_time, _ = tickets.mint("credential-b", "run-3")
    clock.now += 59
    assert tickets.redeem(in_time, "run-3") == "credential-b"
    assert [tickets.redeem(bad, "run-1") for bad in (None, "", "st_never-minted", "credential-a")] == [None] * 4


def test_stream_ticket_the_21st_unused_one_drops_that_credentials_oldest(monkeypatch):
    """Catches unused tickets piling up without end, or one client pushing out another's."""
    _run_clock(monkeypatch, tickets)
    other, _ = tickets.mint("credential-b", "run-9")
    raws = [tickets.mint("credential-a", "run-1")[0] for _ in range(21)]
    assert [tickets.redeem(raw, "run-1") for raw in raws[:2]] == [None, "credential-a"]
    assert tickets.redeem(other, "run-9") == "credential-b"


def test_stream_ticket_the_31st_in_a_minute_is_refused_for_that_credential_only(monkeypatch):
    """Catches a looping client minting for ever, or its limit blocking everybody."""
    clock = _run_clock(monkeypatch, tickets)
    for _ in range(30):
        tickets.mint("credential-a", "run-1")
    with pytest.raises(tickets.TooMany) as exc:
        tickets.mint("credential-a", "run-1")
    assert exc.value.retry_after >= 1
    assert tickets.redeem(tickets.mint("credential-b", "run-9")[0], "run-9") == "credential-b"
    clock.now += exc.value.retry_after
    assert tickets.mint("credential-a", "run-1")[0].startswith("st_")        # the wait it named is enough


# --- the admin CLI (B4, B8) ----------------------------------------------------------------
def _run_typed(monkeypatch, *answers) -> list:
    """What the operator types at the password prompts, in order. Returns the answers not asked for."""
    left = list(answers)
    monkeypatch.setattr(admin_cli, "getpass", SimpleNamespace(getpass=lambda prompt: left.pop(0)))
    return left


def test_admin_cli_init_makes_the_first_admin_only_and_never_shows_the_password(_run_fast_kdf, monkeypatch, capsys):
    """Catches `init` adding a second admin on a live server, or a mistyped password being stored."""
    _run_typed(monkeypatch, _RUN_PASSWORD, "a different one")
    with pytest.raises(SystemExit, match="passwords differ"):
        admin_cli.main(["init", "ann"])
    assert admins.count() == 0
    _run_typed(monkeypatch, _RUN_PASSWORD, _RUN_PASSWORD)
    assert admin_cli.main(["init", "Ann"]) == 0
    left = _run_typed(monkeypatch, _RUN_PASSWORD, _RUN_PASSWORD)
    with pytest.raises(SystemExit, match="already exists"):
        admin_cli.main(["init", "ben"])
    assert [a["username"] for a in admins.list_admins()] == ["ann"] and len(left) == 2     # refused before asking
    assert _RUN_PASSWORD not in "".join(capsys.readouterr())
    assert [(e["event"], e["actor"], e["fields"]) for e in _audit()] == [("admin_created", "cli", {"username": "ann"})]


def test_admin_cli_reissue_shows_the_new_token_once_and_the_list_never(capsys):
    """Catches a secret in the token list, or a reissue that leaves the lost token working."""
    ana, ben = _user("ana"), _user("ben")
    assert admin_cli.main(["reissue", ana["id"]]) == 0
    raw = capsys.readouterr().out.strip().splitlines()[-1]
    record, _ = store.check_token(raw)
    assert record["profile_id"] == ana["profile_id"] and store.check_token(ana["token"]) == (None, "revoked")
    assert admin_cli.main(["tokens"]) == 0
    listed = capsys.readouterr().out
    assert all(t["id"] in listed and t["token_hash"] not in listed for t in _tokens())
    assert not any(secret in listed for secret in (raw, ana["token"], ben["token"]))
    assert admin_cli.main(["reissue", ana["id"]]) == 1                       # already replaced
    assert capsys.readouterr().err.startswith("Refused: ")
    (line,) = _audit()
    assert (line["event"], line["actor"], line["profile_id"]) == ("token_reissued", "cli", ana["profile_id"])
    assert line["fields"] == {"token_id": ana["id"], "new_token_id": record["id"]}


def test_audit_cli_approve_changes_nothing_when_its_line_cannot_be_written(monkeypatch, tmp_path):
    """Catches a token handed out with no record of it (DEC-287)."""
    waiting = store.create_request("ana")
    (tmp_path / "blocker").write_text("x", encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(logplane, "LOG_DIR", tmp_path / "blocker" / "logplane")
        with pytest.raises(SystemExit, match="Nothing was approved or reissued"):
            admin_cli.main(["approve", waiting["id"]])
    assert _run_request(waiting["id"])["status"] == "pending"
    assert _tokens() == [] and _profiles() == []
    assert admin_cli.main(["approve", waiting["id"]]) == 0                   # and the same request still works
    assert [(e["event"], e["actor"]) for e in _audit()] == [("request_approved", "cli")]


def test_audit_cli_logout_all_says_whose_sessions_it_ended(_run_fast_kdf):
    """Catches 'one admin signed out' and 'everyone signed out' reading the same in the log."""
    for name in ("ann", "ben"):
        admins.create_admin(name, _RUN_PASSWORD)
    for name in ("ann", "ann", "ben"):
        admins.login(name, _RUN_PASSWORD)
    assert admin_cli.main(["logout-all", " ANN "]) == 0
    assert [r["username"] for r in _rows("admin_sessions")] == ["ben"]
    assert admin_cli.main(["logout-all"]) == 0
    assert _rows("admin_sessions") == []
    assert [(e["event"], e["actor"], e["fields"]) for e in _audit()] == [
        ("admin_sessions_ended", "cli", {"username": "ann", "count": 2}),
        ("admin_sessions_ended", "cli", {"all": True, "count": 1})]


# --- CV uploads and which runs still need them (D1, D2) ----------------------------------------
def _run_cv_entry(owner: str, cv_id: str) -> dict | None:
    return read_json(config.CV_UPLOADS_DIR / owner / "cv" / "index.json", default=None)["cvs"].get(cv_id)


def test_cv_upload_says_whether_it_stored_something_new(cv_parse):
    """Catches a re-upload of an older CV reported as new: Cancel would then delete a CV still in use (DEC-243)."""
    one, _, stored = cv_store.ingest_upload("p-a", PDF, "one.pdf", 4)
    assert stored == "pending"
    cv_store.confirm("p-a", one["id"])
    again, _, stored = cv_store.ingest_upload("p-a", PDF, "renamed.pdf", 4)
    assert (stored, again["id"], again["filename"]) == ("current", one["id"], "one.pdf")      # the entry on file
    two, _, stored = cv_store.ingest_upload("p-a", PDF + b" two", "two.pdf", 4)
    assert stored == "pending"
    cv_store.confirm("p-a", two["id"])
    older, _, stored = cv_store.ingest_upload("p-a", PDF, "one.pdf", 4)
    assert (stored, older["id"]) == ("kept", one["id"])
    assert cv_store.current_summary("p-a")["id"] == two["id"]                # looking at it did not switch to it


def test_cv_a_run_still_needs_keeps_its_file_through_every_later_upload(cv_parse):
    """Catches a second re-upload forgetting the run, so that the next upload deletes its file (DEC-253)."""
    old, _, _ = cv_store.ingest_upload("p-a", PDF, "old.pdf", 4)
    cv_store.confirm("p-a", old["id"])
    assert cv_store.delete("p-a", old["id"], in_use={old["id"]}) is True
    assert cv_store.current_summary("p-a") is None and cv_store.resolve_path("p-a") is None
    assert cv_store.confirm("p-a", old["id"]) is None                        # deleted: no way back but a new upload
    for _ in range(2):
        assert cv_store.ingest_upload("p-a", PDF, "old.pdf", 4)[2] == "pending"
    two, _, _ = cv_store.ingest_upload("p-a", PDF + b" two", "two.pdf", 4)
    assert _run_cv_entry("p-a", old["id"])["status"] == "deleted"
    assert {f"{old['id']}.pdf", f"{two['id']}.pdf"} <= set(_cv_files("p-a"))
    cv_store.ingest_upload("p-a", PDF + b" three", "three.pdf", 4)
    assert f"{two['id']}.pdf" not in _cv_files("p-a")                        # no run ever named this one
    assert f"{old['id']}.pdf" in _cv_files("p-a")


def test_cv_cancelling_an_upload_never_removes_a_confirmed_one(cv_parse):
    """Catches Cancel in one tab deleting the CV another tab just confirmed (DEC-290)."""
    kept, _, _ = cv_store.ingest_upload("p-a", PDF, "kept.pdf", 4)
    cv_store.confirm("p-a", kept["id"])
    waiting, _, _ = cv_store.ingest_upload("p-a", PDF + b" new", "new.pdf", 4)
    assert cv_store.delete("p-a", kept["id"], pending_only=True) is True     # answered, but left alone
    assert cv_store.delete("p-a", waiting["id"], pending_only=True) is True
    assert cv_store.delete("p-a", "unknown", pending_only=True) is False
    assert cv_store.delete("p-b", kept["id"], pending_only=True) is False
    assert cv_store.current_summary("p-a")["id"] == kept["id"]
    assert f"{kept['id']}.pdf" in _cv_files("p-a") and f"{waiting['id']}.pdf" not in _cv_files("p-a")


def test_cv_ids_in_use_come_from_running_and_saved_runs_of_that_account_only(monkeypatch):
    """Catches a cancelled upload deleting the file of a paused run, or one account's runs pinning another's CV."""
    owner = "p-cv-owner"
    monkeypatch.setitem(registry._runs, "live0001", _run("live0001", owner=owner, cv={"id": "in-memory"}))
    monkeypatch.setitem(registry._runs, "live0002", _run("live0002", owner="p-other", cv={"id": "not-mine"}))
    for run_id, who, cv, extra in (("saved001", owner, {"id": "saved"}, {}), ("saved002", "p-other", {"id": "theirs"}, {}),
                                   ("saved003", owner, None, {}), ("saved004", owner, {"id": "erased"}, {"cv_erased_at": _RUN_PAST})):
        write_json(config.RUNS_DIR / f"{run_id}.json", {"id": run_id, "owner": who, "cv": cv, "events": [], **extra})
    assert registry.cv_ids_in_use(owner) == {"in-memory", "saved"}
    assert registry.cv_ids_in_use("") == set()


# --- what a user reads when a run fails (B2) ------------------------------------------------------
def test_run_error_message_is_a_fixed_sentence_for_each_kind_of_failure():
    """Catches a renamed provider error falling back to the generic sentence, or raw error text shown to a user."""
    from agents import base
    from langgraph.errors import GraphRecursionError

    secret = "/srv/private/cv.pdf for account 17"
    expected = [
        (base.QuotaExhaustedError, "quota is used up"), (base.RateLimitedError, "limiting requests"),
        (base.ProviderUnavailable, "could not be reached"), (base.TransientError, "could not be reached"),
        (base.EmptyOutputError, "empty or cut-off"), (base.TruncatedOutputError, "empty or cut-off"),
        (GraphRecursionError, "too many times"), (FileNotFoundError, "file this run needs is missing"),
        (ValueError, "A step failed. The details are in the server log."),
    ]
    for kind, sentence in expected:
        message = worker.user_message(kind(secret))
        assert sentence in message and "private" not in message and "17" not in message, kind.__name__


# --- a rebuild killed half way ---------------------------------------------------------------------
@pytest.mark.parametrize("on_disk, says", [
    (["profile__old", "documents"], "interrupted mid-swap"), (["documents"], "has not been built"),
], ids=["left-over", "never-built"])
def test_index_problem_tells_an_interrupted_rebuild_from_no_index(monkeypatch, on_disk, says):
    """Catches telling the operator to rebuild from nothing while the old index sits one rename away (KB-2)."""
    import chromadb

    monkeypatch.setattr(chromadb, "PersistentClient", lambda path: SimpleNamespace(list_collections=lambda: on_disk))
    problem = backend_vectorstore.profile_index_problem()
    assert says in problem and ("'profile__old'" in problem) is ("profile__old" in on_disk)


# --- one index write per profile entry (#145.6) and the text it embeds ------------------------------
class _RunVectors:
    """The two vector-store calls the entry index makes, recorded."""

    def __init__(self):
        self.texts: dict[str, str] = {}
        self.before_add = lambda: None

    def add(self, collection, ids, texts, metadatas):
        self.before_add()
        self.texts.update(zip(ids, texts))

    def delete(self, collection, ids):
        for id_ in ids:
            self.texts.pop(id_, None)
        return len(ids)


@pytest.fixture
def _run_vectors(monkeypatch):
    vectors = _RunVectors()
    monkeypatch.setattr(profile_routes, "get_vector_store", lambda: vectors)
    monkeypatch.setattr(profile_routes, "_types_checked", True)
    return vectors


def _run_saved_entries(*names) -> list[dict]:
    rows = [{"id": f"e{i}", "owner": f"p-{i}", "section": "skills", "record": {"name": n}} for i, n in enumerate(names)]
    write_json(profile_routes.MANUAL_ENTRIES, rows)
    return rows


def test_profile_index_a_slow_older_edit_never_overwrites_the_newer_text(_run_vectors):
    """Catches the last index thread to finish winning with the text it was started with (#145.6)."""
    older, other = _run_saved_entries("Pascal", "Fortran")
    newer = {**older, "record": {"name": "Rust"}}
    write_json(profile_routes.MANUAL_ENTRIES, [newer, other])
    profile_routes._index_entry(newer)
    profile_routes._index_entry(older)                                       # the first edit's thread, finishing last
    assert set(_run_vectors.texts) == {"skill:e0"} and "Rust" in _run_vectors.texts["skill:e0"]
    assert "Pascal" not in _run_vectors.texts["skill:e0"]


def test_profile_index_an_entry_deleted_while_it_was_embedded_leaves_no_vector(_run_vectors):
    """Catches a deleted entry coming back as a searchable vector nobody owns (DEC-293)."""
    gone, kept = _run_saved_entries("Pascal", "Fortran")
    profile_routes._index_entry(kept)
    _run_vectors.before_add = lambda: write_json(profile_routes.MANUAL_ENTRIES, [kept])       # the delete lands now
    profile_routes._index_entry(gone)
    assert set(_run_vectors.texts) == {"skill:e1"}
    assert read_json(profile_routes.MANUAL_ENTRIES) == [kept]


def test_profile_index_embeds_the_text_a_rebuild_would(_run_vectors, monkeypatch):
    """Catches a second copy of the text rule: a rebuild would then change what search finds (DEC-263)."""
    from vectordb import ingest

    monkeypatch.setattr(ingest, "_build_profile_text", lambda entry: f"rebuilt:{entry['id']}")
    for row in _run_saved_entries("Pascal", "Fortran"):
        profile_routes._index_entry(row)
    assert _run_vectors.texts == {"skill:e0": "rebuilt:e0", "skill:e1": "rebuilt:e1"}


def test_profile_index_marks_the_entry_when_the_text_rule_cannot_be_loaded(_run_vectors, monkeypatch):
    """Catches a failed import dying silently on the index thread: the entry looks saved and is never found."""
    first, _ = _run_saved_entries("Pascal", "Fortran")
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "vectordb.ingest", None)                      # every import of it now fails
        profile_routes._index_entry(first)
    assert [e.get("index_error") for e in read_json(profile_routes.MANUAL_ENTRIES)] == [
        profile_routes.INDEX_FAILED_DEFAULT, None]
    profile_routes._index_entry(first)
    assert "index_error" not in read_json(profile_routes.MANUAL_ENTRIES)[0]  # a good index clears it
    assert set(_run_vectors.texts) == {"skill:e0"}


def test_profile_index_reports_a_section_table_that_drifted_from_the_rebuild_once(monkeypatch, caplog):
    """Catches the save and the rebuild typing one section differently with nothing in the log, or a line per save."""
    from vectordb import ingest

    assert ingest.BUILD_PROFILE_TYPES == profile_routes.SECTION_TYPES
    monkeypatch.setattr(profile_routes, "_types_checked", False)
    monkeypatch.setattr(ingest, "BUILD_PROFILE_TYPES", {**profile_routes.SECTION_TYPES, "skills": "talent"})
    with caplog.at_level("ERROR", logger="backend"):
        profile_routes._check_section_types()
        profile_routes._check_section_types()
    assert len([r for r in caplog.records if "SECTION_TYPES" in r.getMessage()]) == 1


# --- found while writing these tests -----------------------------------------------
def test_a_damaged_byte_in_a_log_spoils_only_its_own_line():
    """Catches one non-UTF-8 byte making every log read fail (/logs/mine, the admin view, the export)."""
    logplane.write("audit", event="login_ok", actor="account", profile_id="p-00000001")
    with (logplane.LOG_DIR / "audit.jsonl").open("ab") as fh:
        fh.write(b'{"event": "\xff\xfe broken\n')
    logplane.write("audit", event="login_ok", actor="account", profile_id="p-00000001")
    assert len(logplane.for_user("p-00000001", limit=None)["entries"]) == 2


def test_every_database_connection_overwrites_what_it_frees():
    """Catches an ordinary update leaving an old copy of a row in the file, out of reach of a later delete."""
    with db.transaction() as conn:
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    with db.reading() as conn:
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1


def test_a_waiting_topup_never_shows_a_stranger_that_the_name_exists():
    """Catches the open sign-up route answering "already awaiting review" for a real account's top-up."""
    tok = _user("Alice")
    store.create_topup_request(store.identity_of(store.resolve_token(tok["token"])))
    assert store.create_request("ALICE")["status"] == "pending"             # like any free name
    with pytest.raises(store.DuplicatePending):
        store.create_request("alice")                                       # a waiting sign-up still counts


def test_removing_an_old_runs_files_removes_its_empty_folder_only():
    """Catches the token id staying as a folder name, or a folder with another file (or the root) going too."""
    alone, shared = config.OUTPUTS_DIR / "t-0000000a", config.OUTPUTS_DIR / "t-0000000b"
    for folder in (alone, shared):
        folder.mkdir(parents=True)
        (folder / "cv.md").write_text("x", encoding="utf-8")
    (shared / "other.md").write_text("y", encoding="utf-8")
    for folder in (alone, shared):
        account_delete._drop_exports({"events": [
            {"type": "run_done", "final": {"export": {"md": f"{folder.name}/cv.md"}}}]})
    assert not alone.exists()
    assert [p.name for p in shared.iterdir()] == ["other.md"]


# =============================================================================
# The rest of the backend's open list (2026-12-25): the background index erase,
# the started line of an account delete, and closing a run twice (DEC-420..425).
# =============================================================================
@pytest.mark.parametrize("keep_deleted, left", [(False, ["account_delete_started"]), (True, ["account_deleted"])],
                         ids=["while-deleting", "afterwards"])
def test_forget_keeps_the_started_line_only_until_the_account_is_gone(keep_deleted, left):
    """Catches a delete that broke off leaving no trace, or a finished one leaving two lines (DEC-421)."""
    for event in ("account_delete_started", "account_deleted", "user_logout"):
        logplane.write("audit", event=event, actor="account", profile_id="p-a")
    logplane.forget({"p-a"}, keep_deleted=keep_deleted)
    assert _p5_log_events("audit") == left


@pytest.fixture
def _erasing(monkeypatch):
    """index_erase with a store that answers from `script` ("ok", "fail", or a callable) and a clock that only records."""
    config.VECTORDB_DIR.mkdir(parents=True)
    seen = SimpleNamespace(script=[], erases=0, slept=[], started=[])

    def erase_deleted():
        seen.erases += 1
        step = seen.script.pop(0)
        if callable(step):
            step()
        elif step == "fail":
            raise RuntimeError("text of a deleted entry")

    def thread(target, args=(), name=None, daemon=None):
        assert daemon is True
        return SimpleNamespace(start=lambda: seen.started.append(args))

    monkeypatch.setattr(index_erase, "get_vector_store", lambda: SimpleNamespace(erase_deleted=erase_deleted))
    monkeypatch.setattr(index_erase, "time", SimpleNamespace(sleep=seen.slept.append))
    monkeypatch.setattr(index_erase, "threading", SimpleNamespace(Thread=thread))
    return seen


def test_deletes_close_together_share_one_index_erase(_erasing):
    """Catches a file rewrite per delete, or a delete that lands during an erase never being erased (DEC-420)."""
    for _ in range(3):
        _REAL_ERASE_REQUEST()
    assert _erasing.started == [(index_erase.GATHER_SECONDS,)] and index_erase._marker().exists()
    _erasing.script = [_REAL_ERASE_REQUEST, "ok"]                        # a fourth delete, while the first erase runs
    index_erase._run(*_erasing.started[0])
    assert _erasing.erases == 2 and len(_erasing.started) == 1
    assert not index_erase._marker().exists() and index_erase._running is False


def test_an_index_erase_that_fails_is_retried_and_survives_a_restart(_erasing, caplog):
    """Catches deleted text left on disk for good after one failed erase, or its text in the server log."""
    _REAL_ERASE_REQUEST()
    _erasing.script = ["fail"] * (1 + len(index_erase.RETRY_AFTER_SECONDS))
    index_erase._run(0)
    assert _erasing.slept == [0, *index_erase.RETRY_AFTER_SECONDS]
    assert index_erase._marker().exists() and index_erase._running is False
    assert "RuntimeError" in caplog.text and "text of a deleted entry" not in caplog.text


def test_an_erase_still_owed_is_picked_up_at_the_next_start_only(monkeypatch):
    """Catches a restart forgetting the erase, or every start loading the embedder for nothing."""
    index_erase.resume()
    assert ERASE_ASKED == []
    config.VECTORDB_DIR.mkdir(parents=True)
    index_erase._marker().touch()
    index_erase.resume()
    assert ERASE_ASKED == [1]


def test_closing_a_run_twice_teaches_the_agents_once():
    """Catches doubled learning rows when a restart fell between saving them and the end of the run (DEC-425)."""
    values = {"gate_feedback": [{"gate": "gate4_document", "decision": "approve"}]}
    graph = SimpleNamespace(get_state=lambda cfg: SimpleNamespace(values=values))

    def close(run_id, mode="live"):
        return worker._close({"id": run_id, "owner": "p-a", "mode": mode}, graph, {})["final"]

    assert close("run-1")["learning"]["feedback_rows"] == 1
    again = close("run-1")
    assert again["review"]["approved"] is True and again["learning"]["feedback_rows"] == 1   # what the run has, not what was added
    assert close("run-2")["learning"]["feedback_rows"] == 1              # another run of the same account still teaches
    assert "offline" in close("run-1", mode="offline")["learning"]
    rows = learning_store.account_memory("p-a")["document"]["feedback"]
    assert [r["run_id"] for r in rows] == ["run-1", "run-2"]


def test_a_delete_during_the_last_failing_erase_gets_its_own_retries(_erasing):
    """Catches a delete absorbed by an erase that then gives up (DEC-420)."""
    def last_try():
        _REAL_ERASE_REQUEST()                                            # a delete lands while it runs
        raise RuntimeError("still failing")

    _REAL_ERASE_REQUEST()
    _erasing.script = ["fail"] * len(index_erase.RETRY_AFTER_SECONDS) + [last_try, "ok"]
    index_erase._run(0)
    assert _erasing.script == [] and len(_erasing.started) == 1
    assert not index_erase._marker().exists() and index_erase._running is False


def test_a_restart_finishes_the_log_cleanup_of_a_deleted_account_only():
    """Catches a second line left for good, or a live account's log emptied after a commit that failed (DEC-421)."""
    alive = _user("alice")["profile_id"]
    for pid in (alive, "p-0000dead"):
        for event in ("user_logout", "account_delete_started", "account_deleted"):
            logplane.write("audit", event=event, actor="account", profile_id=pid)
    logplane.write("audit", event="account_delete_started", actor="account", profile_id="p-0000half")
    before = [e for e in _audit() if e["profile_id"] == alive]
    account_delete.finish_log_cleanup()
    left = _audit()
    assert [e["event"] for e in left if e["profile_id"] == "p-0000dead"] == ["account_deleted"]
    assert [e for e in left if e["profile_id"] == alive] == before
    assert [e["event"] for e in left if e["profile_id"] == "p-0000half"] == ["account_delete_started"]


def _closing(values, run_id="run00001", mode="live") -> dict:
    graph = SimpleNamespace(get_state=lambda cfg: SimpleNamespace(values=values))
    return worker._close({"id": run_id, "owner": "p-a", "mode": mode}, graph, {})


def test_closing_a_run_again_adds_the_learning_rows_a_crash_left_out(monkeypatch):
    """Catches the user's later corrections lost for good, or the first one doubled, after a restart (DEC-425, DEC-518)."""
    values = {"gate_feedback": [{"gate": "gate4_document", "decision": "edit", "edited_payload": {
        "draft": "- one\n- same\n- two", "content": "- ONE\n- same\n- TWO"}}]}
    real, calls = learning_store.save_correction, []

    def dies_on_the_second(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(learning_store, "save_correction", dies_on_the_second)
        assert _closing(values) == {"final": None, "final_error": "OSError"}
    assert len(calls) == 2
    assert _closing(values)["final"]["learning"] == {"feedback_rows": 1, "corrections": 2}
    saved = learning_store.account_memory("p-a")["document"]
    assert [(r["before"], r["after"]) for r in saved["corrections"]] == [("one", "ONE"), ("two", "TWO")]
    assert len(saved["feedback"]) == 1


@pytest.mark.parametrize("mode", ["offline", "live"])
def test_closing_a_run_on_a_later_day_leaves_one_saved_cv(mode):
    """Catches a copy of the CV its owner can neither see nor delete, after a restart over midnight (DEC-518)."""
    folder = config.OUTPUTS_DIR / "p-a"
    folder.mkdir(parents=True)
    first = ("2026-01-01_run00001_cv.md", "2026-01-01_run00001_cv.txt")
    for name in (*first, "2026-01-01_run00002_cv.md"):                   # the last one is another run's
        (folder / name).write_text("first copy", encoding="utf-8")
    values = {"gate_feedback": [{"gate": "gate4_document", "decision": "approve"}],
              "document": {"kind": "cv", "content": "# The CV"}}
    final = _closing(values, mode=mode)["final"]
    assert final["export"] == {"md": f"p-a/{first[0]}", "txt": f"p-a/{first[1]}"}
    assert sorted(p.name for p in folder.iterdir()) == [*first, "2026-01-01_run00002_cv.md"]
    assert "The CV" in (folder / first[0]).read_text(encoding="utf-8")
    assert (folder / "2026-01-01_run00002_cv.md").read_text(encoding="utf-8") == "first copy"


def test_an_index_erase_no_thread_can_run_is_not_forgotten(_erasing, monkeypatch):
    """Catches `_running` left on after a failed start: no later delete would ever be erased (DEC-420)."""
    def no_thread(**kwargs):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(index_erase, "threading", SimpleNamespace(Thread=no_thread))
        _REAL_ERASE_REQUEST()                                            # and it never fails the delete that asked
    assert index_erase._running is False and index_erase._marker().exists()
    _REAL_ERASE_REQUEST()
    assert len(_erasing.started) == 1


def test_an_index_erase_still_runs_when_its_note_cannot_be_written(_erasing, monkeypatch, tmp_path, caplog):
    """Catches a full disk failing the user's delete, or stopping the erase it asked for (DEC-420)."""
    monkeypatch.setattr(config, "VECTORDB_DIR", tmp_path / "missing" / "chroma")
    _REAL_ERASE_REQUEST()
    assert "a restart would forget it" in caplog.text
    _erasing.script = ["ok"]
    index_erase._run(*_erasing.started[0])
    assert _erasing.erases == 1 and index_erase._running is False


def test_a_log_that_cannot_be_read_never_stops_the_server_from_starting(monkeypatch, caplog):
    """Catches a boot refused, or a file path in the server log, over a clean-up that can wait (DEC-421)."""
    def unreadable(kind):
        raise OSError("/srv/private/audit.jsonl")

    monkeypatch.setattr(logplane, "_read_all", unreadable)
    account_delete.finish_log_cleanup()
    assert "OSError" in caplog.text and "/srv/private" not in caplog.text


def test_only_the_latest_replaced_uploads_are_remembered(cv_parse):
    """Catches the CV index growing with every upload, or keeping the oldest ids instead of the newest (DEC-424)."""
    kept = cv_store._REPLACED_KEPT
    ids = [cv_store.ingest_pending("p-a", PDF + str(n).encode(), f"{n}.pdf", 4)[0]["id"] for n in range(kept + 3)]
    index = read_json(config.CV_UPLOADS_DIR / "p-a" / "cv" / "index.json")
    assert index["replaced"] == ids[2:-1] and len(index["replaced"]) == kept
    assert cv_store.confirm("p-a", ids[0]) is None                       # too old to be known: "not yours", as before
    with pytest.raises(cv_store.CvReplaced):
        cv_store.confirm("p-a", ids[-2])
    assert _cv_files("p-a") == sorted(["index.json", f"{ids[-1]}.pdf"])


def test_a_replaced_upload_a_run_still_names_keeps_its_file_and_cannot_be_used(cv_parse):
    """Catches the file a saved run needs going with the replaced upload, or that upload coming back as the CV (DEC-424)."""
    folder = config.CV_UPLOADS_DIR / "p-a" / "cv"
    folder.mkdir(parents=True)
    (folder / "kept01.pdf").write_bytes(b"old")
    write_json(folder / "index.json", {"current_id": None, "cvs": {"kept01": {
        "id": "kept01", "filename": "a.pdf", "size_bytes": 3, "pages": 1, "uploaded_at": "2026-12-24T00:00:00+00:00",
        "stored_name": "kept01.pdf", "status": "pending", "retained": True}}})
    cv_store.ingest_pending("p-a", PDF, "b.pdf", 4)
    assert (folder / "kept01.pdf").read_bytes() == b"old"
    with pytest.raises(cv_store.CvReplaced):
        cv_store.confirm("p-a", "kept01")
    assert cv_store.current_summary("p-a") is None and cv_store.is_older("p-a", "kept01")   # its owner can still delete it


def test_a_user_sees_which_agent_called_a_model_and_how_long_only():
    """Catches the provider, model, tokens or an error of a model call shown to a user (DEC-426)."""
    fields = {"agent": "critic", "provider": "groq", "model": "a-model", "calls": 2, "tokens_in": 900, "tokens_out": 40,
              "duration_s": 3.2, "waited_s": 1.0, "fallback": True, "error": "RateLimitError"}
    logplane.write("llm", event="llm_call", actor="account", profile_id="p-a", run_id="run00001", fields=fields)
    (mine,) = logplane.for_user("p-a", kind="llm")["entries"]
    assert (mine["event"], mine["run_id"]) == ("llm_call", "run00001")
    assert mine["fields"] == {"agent": "critic", "duration_s": 3.2}
    assert logplane.for_user("p-b")["entries"] == []
    logplane.forget({"p-a"})                                             # an account's delete takes these lines too
    assert logplane.query("llm")["entries"] == []
