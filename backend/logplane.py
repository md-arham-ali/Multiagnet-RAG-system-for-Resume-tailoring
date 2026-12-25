"""
The log plane: records *about* what happened, kept apart from every user's
vault (backend/bugs.md "2026-10-09 (design)" §5).

Five kinds are designed for. `audit` is written by the routes and by
`backend/app.py` (a global handler that logs every 403 automatically, so a
new ownership check doesn't need its own explicit log line to be covered),
`run` by `backend/runs/`, `llm` by `agents/base.py` (one line per live model
call of a run, DEC-517). Nothing writes `retrieval` or `system` yet.

Storage: one append-only JSONL file per kind under
`config.BASE_DIR/logs/logplane/<kind>.jsonl`. Append, never rewrite — a log
write is O(1) and a crash mid-write can corrupt at most the last line, never
the history before it. (`backend/jsonstore.py`'s read-modify-write +
atomic-replace pattern is right for a file with a handful of records that
all get rewritten together, like `tokens.json`; it would make every single
log line cost O(n) here, which is the wrong trade for an append-only trail. The one rewrite is `forget`, for a
deleted account.)

**The rule that makes "admin sees everything" safe: never log secrets or
content.** No token, no API key — log `token_id`/`profile_id` only. No raw
CV, profile, or free-text answer — log the id, never the text. This is what
lets the admin read every line here without the log plane becoming a second,
unprotected copy of every vault. Enforced by convention at each call site
(review before adding a field to any `write()` call above), not scanned for
here — see `_USER_VISIBLE_FIELDS` below for the complementary rule about what
a NON-admin gets to see of their own entries.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config

log = logging.getLogger("backend")

# Overridable like KB_AUTH_DIR / RUNS_DIR / CV_UPLOADS_DIR (Pipeline Infra ask
# B7, DEC-261): a smoke server `scripts/dev.py` starts with scratch folders
# used to keep its throwaway accounts' audit/run/llm lines in the REAL log
# plane. `config.LOGPLANE_DIR` wins if that lane adds it, then env
# `LOGPLANE_DIR`, then the old default. Read once at import (the smoke server
# is a fresh process); tests still monkeypatch `LOG_DIR` directly.
LOG_DIR = Path(getattr(config, "LOGPLANE_DIR", None) or os.getenv("LOGPLANE_DIR")
               or (config.BASE_DIR / "logs" / "logplane"))

KINDS = ("audit", "run", "llm", "retrieval", "system")

MAX_LIMIT = 500

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


def _lock_for(kind: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(kind)
        if lock is None:
            lock = _locks[kind] = threading.Lock()
        return lock


def _path(kind: str) -> Path:
    if kind not in KINDS:
        raise ValueError(f"unknown log kind {kind!r}")
    return LOG_DIR / f"{kind}.jsonl"


@contextmanager
def _locked(kind: str):
    """This kind's file, held against other threads and other processes: the
    admin CLI appends to the same files, and `forget` replaces them. The lock is
    a file of its own, because the log file itself may be replaced."""
    path = _path(kind)
    with _lock_for(kind):
        path.parent.mkdir(parents=True, exist_ok=True)
        with (path.parent / f".{kind}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)   # released when it closes
            yield path


def write(kind: str, *, event: str, actor: str, profile_id: str | None = None,
          run_id: str | None = None, fields: dict[str, Any] | None = None,
          critical: bool = False) -> None:
    """Append one entry.

    By default, never raises into the caller's own request — a failed log
    write must not fail the operation it was recording (the same stance
    `backend/routes/profile.py` already takes for a failed vector embed:
    write what matters first, log the side-channel, don't 500 the user over
    the side-channel failing).

    `critical=True` inverts that for the one call site where it must:
    `§2`'s admin cross-vault access ("writes an audit entry first — if that
    audit write fails, access is refused"). There, the log write IS the
    thing being guarded on, so a failure has to re-raise rather than be
    swallowed, or "audited" would be a lie the one time it matters most.
    """
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        "event": event,
        "profile_id": profile_id,
        "run_id": run_id,
        "actor": actor,
        "fields": fields or {},
    }
    try:
        # Serialise BEFORE opening anything: an unserialisable field (a
        # caller's mistake, not a disk problem) must leave nothing behind —
        # no directory, no empty file — same as any other failed write.
        # json.dumps as an argument to an already-open file's .write() would
        # create the file first and raise second, which is the wrong order.
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _locked(kind) as path:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        log.exception("log-plane write failed: kind=%s event=%s", kind, event)
        if critical:
            raise


def forget(owners: set[str], run_ids: set[str] = frozenset(),
           request_ids: set[str] = frozenset(), keep_deleted: bool = True) -> None:
    """Remove a deleted account's lines from every log (DEC-402): those naming
    one of `owners` (its profile id, its token ids), one of its runs or one of
    its access requests. The one place a log is rewritten: through a temp file,
    so a crash keeps the old file whole. A line that does not parse is kept.
    `keep_deleted=False` is for a delete still under way: it also removes an
    `account_deleted` line, which is false while the account still exists (an
    earlier try failed right after writing it), and keeps
    `account_delete_started` (DEC-421). Afterwards that line goes too. Raises if a log cannot be read or written."""
    if not owners or not all(owners):
        raise ValueError("forget() needs the account's ids")

    def theirs(line: str) -> bool:
        try:
            entry = json.loads(line)
        except ValueError:
            return False
        if not isinstance(entry, dict):
            return False
        if entry.get("event") == "account_deleted":
            return not keep_deleted and entry.get("profile_id") in owners
        if entry.get("event") == "account_delete_started" and not keep_deleted:
            return False
        fields = entry.get("fields")
        return (entry.get("profile_id") in owners or entry.get("run_id") in run_ids
                or (isinstance(fields, dict) and fields.get("request_id") in request_ids))

    for kind in KINDS:
        with _locked(kind) as path:
            if not path.exists():
                continue
            with path.open("r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
                lines = fh.readlines()
            kept = [line for line in lines if not theirs(line)]
            if len(kept) == len(lines):
                continue
            tmp = path.with_name(f".{path.name}.tmp")
            try:
                with tmp.open("w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
                    fh.writelines(kept)
                os.chmod(tmp, path.stat().st_mode & 0o777)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)


def _read_all(kind: str) -> list[dict]:
    path = _path(kind)
    if not path.exists():
        return []
    out = []
    # "replace": a damaged byte spoils its own line, not the read.
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # one corrupt line must not take out the whole log
    return out


CURSOR_SEP = "|"


def _positioned(kinds: list[str]) -> list[tuple[str, str, int, dict]]:
    """Every entry across `kinds`, each with a total, stable sort position.

    `(ts, kind, line number)` is unique per entry and identical on every
    request: these files are append-only (but for `forget`), so an entry's line never moves, and
    `kinds` is iterated in a fixed order. That totality is what makes the
    cursor below safe — `ts` alone has no way to express "I have already had
    2 of the 3 entries stamped this exact microsecond".
    """
    rows = []
    for kind in kinds:
        for line_no, entry in enumerate(_read_all(kind)):
            rows.append((entry.get("ts", ""), kind, line_no, entry))
    return rows


def _parse_cursor(cursor: str) -> tuple[str, int]:
    """A cursor as `(ts, how many entries at that exact ts were already sent)`.

    Deliberately tolerant: a cursor is an opaque token this module minted, so
    a malformed one is a client error, and degrading to "the start of that
    ts" (possibly re-sending a page) beats raising — this round's whole point
    is that a hand-typed query param can't 500 these routes.
    """
    ts, _, count = (cursor or "").partition(CURSOR_SEP)
    try:
        taken = max(0, int(count))
    except ValueError:
        taken = 0
    return ts, taken


def query(kind: str | None, *, profile_id: str | None = None, run_id: str | None = None,
          event: str | None = None, since: str | None = None, cursor: str | None = None,
          limit: int | None = 100, actor: str | None = None, until: str | None = None,
          events: list[str] | None = None) -> dict:
    """Entries matching the filters, newest first, paginated.

    `profile_id` is the only filter that enforces isolation — callers decide
    whether to pass it (`for_user()` below always does; the admin route only
    when the admin asks for one account). Every other filter is a
    convenience narrower, not a security boundary, so it is never a
    substitute for `profile_id` when isolation is the point of the call.

    **Paging is on `(ts, count-at-that-ts)`, not `ts` alone**
    (bugs_audit_fixed.md #68 item 3). The old cursor was the last entry's
    `ts` and the next page took `ts < cursor`, which dropped *every*
    remaining entry sharing that timestamp — so a tie group straddling a
    page boundary lost its tail silently, with no short page or error to
    show it. Several entries landing in one microsecond is ordinary here: a
    run writes `node_done` in a tight loop, and `kind=None` merges five
    files whose timestamps are unrelated.

    A cursor is only meaningful against the same filters it was minted
    under; changing `kind`/`profile_id`/`since` mid-walk and reusing it is a
    caller error (the position it names is a position in *that* result set).

    B7 (A26) filters, admin route only: `actor` is exact, except that `admin`
    also matches every `admin:<name>` line (old lines say a bare `admin` and
    are never rewritten); `until` is exclusive, the mirror of `since`;
    `events` is a list, any of which matches (`event` stays). `limit=None` is
    every match, for in-process callers only (`/me/export`); a route always
    passes an int, capped at MAX_LIMIT. `next_cursor` is set only when another
    entry exists, so the last page is never an empty one (B7 §2.8).
    """
    limit = None if limit is None else max(1, min(limit, MAX_LIMIT))
    kinds = [kind] if kind else list(KINDS)
    rows = _positioned(kinds)
    if profile_id is not None:
        rows = [r for r in rows if r[3].get("profile_id") == profile_id]
    if run_id is not None:
        rows = [r for r in rows if r[3].get("run_id") == run_id]
    if event is not None:
        rows = [r for r in rows if r[3].get("event") == event]
    if events:
        wanted = set(events)
        rows = [r for r in rows if r[3].get("event") in wanted]
    if actor is not None:
        rows = [r for r in rows if r[3].get("actor") == actor
                or (actor == "admin" and str(r[3].get("actor") or "").startswith("admin:"))]
    if since is not None:
        rows = [r for r in rows if r[0] >= since]
    if until is not None:
        rows = [r for r in rows if r[0] < until]
    # Newest first. Reversing the whole key also puts the latest-appended
    # entry first *within* one timestamp, which is the right reading of
    # "newest" for a tie, and makes the order the cursor counts against
    # deterministic rather than a product of read order.
    rows.sort(key=lambda r: (r[0], r[1], r[2]), reverse=True)

    cursor_ts, taken = _parse_cursor(cursor) if cursor is not None else (None, 0)
    if cursor is not None:
        kept, at_cursor_ts = [], 0
        for row in rows:
            if row[0] > cursor_ts:
                continue            # delivered on an earlier page
            if row[0] == cursor_ts:
                at_cursor_ts += 1
                if at_cursor_ts <= taken:
                    continue        # ...and so were these, inside the tie group
            kept.append(row)
        rows = kept

    page = rows if limit is None else rows[:limit]
    next_cursor = None
    if limit is not None and len(rows) > limit:
        last_ts = page[-1][0]
        # Carry the count forward when the page ended inside the same tie
        # group the incoming cursor was already pointing into.
        carried = taken if last_ts == cursor_ts else 0
        next_cursor = f"{last_ts}{CURSOR_SEP}{carried + sum(1 for r in page if r[0] == last_ts)}"
    # A short page does not necessarily mean "no more" if some were hidden by
    # for_user()'s projection after this slice - see its own docstring.
    return {"entries": [r[3] for r in page], "next_cursor": next_cursor}


# event -> the field names inside `fields` a non-admin may see of their OWN
# entry. An event with no entry here is hidden from a non-admin entirely —
# fail closed (§5: "An event type with no allowlist is hidden from users"),
# so a future event type can't leak a field just by being written.
_USER_VISIBLE_FIELDS: dict[str, frozenset[str]] = {
    "login_ok": frozenset(),
    "login_failed": frozenset(),
    "request_access": frozenset(),
    "request_more": frozenset(),
    "request_approved": frozenset(),
    "request_rejected": frozenset(),
    "forbidden": frozenset({"path"}),
    "document_downloaded": frozenset({"fmt"}),
    "document_deleted": frozenset(),
    "run_resumed": frozenset(),
    # DEC-294: a stop was asked for (by the owner, or an admin: `actor` is
    # never projected). The run's own `run_stopped` follows in the run kind.
    "run_stop_requested": frozenset(),
    # DEC-414: an admin answered a review. Never the typed feedback or answers.
    "review_answered": frozenset({"gate", "decision"}),
    # DEC-293: one Build-Profile entry or checkpoint answer deleted, and its
    # embedding. The section only, never the entry's text.
    "profile_entry_deleted": frozenset({"section"}),
    # #145.4: one entry edited (by its owner or an admin). Section only.
    "profile_entry_edited": frozenset({"section"}),
    # DEC-401: the account deleted a CV; `runs` = how many past runs its text was
    # erased from. Never the file name or the CV id.
    "cv_deleted": frozenset({"runs"}),
    # DEC-421: a delete began. Seen only if it failed part way: once the account
    # is gone this line is removed and `account_deleted` stays.
    "account_delete_started": frozenset(),
    # DEC-402: the one line left of a deleted account. Nobody can sign in to see
    # it; listed because every event written needs a classification.
    "account_deleted": frozenset(),
    # The account exported itself. Size only - the zip's contents are this
    # account's own data, and naming them here would duplicate it into the log.
    "account_exported": frozenset({"bytes"}),
    # Deliberately visible, not hidden: a user should be able to see that an
    # admin opened their vault, even though they can't see which admin did
    # it (that's `actor`, which `_project()` never includes) or any content
    # from the access itself.
    "admin_data_access": frozenset({"resource"}),
    # B4/B3: a user may see that their own token was revoked (by the CLI or,
    # later, the console) - never who did it (`actor` is never projected).
    "token_revoked": frozenset(),
    # A user may also see that their token was replaced (a new one on the same
    # account) - never which admin did it, and never either token id.
    "token_reissued": frozenset(),
    # B7 console: a token issued straight onto the account, and runs granted to
    # it. The account may see that it happened and how many runs; never which
    # admin (`actor`) and never a token id.
    "token_issued": frozenset({"runs"}),
    "runs_granted": frozenset({"runs"}),
    # Admin-only events (B4). Written with profile_id=None, so `for_user()`
    # never selects them for a user; listed so every event written has a
    # classification (pinned: test_every_event_the_backend_writes_has_a_projection_entry).
    "admin_login_ok": frozenset(),
    "admin_login_failed": frozenset(),
    "admin_logout": frozenset(),
    "admin_password_changed": frozenset(),
    "admin_session_locked": frozenset(),
    "admin_created": frozenset(),
    "admin_sessions_ended": frozenset(),
    # A sign-in door refused an attempt (auth/throttle.py). Fields: route, by
    # ("ip"/"name"), count. Never the name or the address. Mostly written with
    # no profile_id (nobody signed in); since B8 a signed-in user's throttled
    # password change names its account, and that user sees the bare event.
    "throttled": frozenset(),
    # B5 user accounts. Shown to the account itself (`/logs/mine`): its own
    # sign-ins, sign-outs, password set/change, a session ended after too many
    # wrong current passwords, sessions ended by the CLI, a state save. Never a
    # name, a password, a hash or a session id in any field.
    "user_login_ok": frozenset(),
    "user_logout": frozenset(),
    "user_password_set": frozenset(),
    "user_password_changed": frozenset({"sessions_ended"}),
    "user_session_locked": frozenset(),
    "user_sessions_ended": frozenset({"count"}),
    "user_state_saved": frozenset({"bytes"}),
    # Admin-only (written with profile_id=None, so for_user() never selects
    # them): a failed sign-in names nobody; a sign-up has no account yet.
    "user_login_failed": frozenset(),
    "account_registered": frozenset(),
    # The `run` kind (backend/bugs.md "2026-10-09 (design)" §5): "own run
    # timeline, node durations, gate decisions, error message" are
    # explicitly user-visible; "stack traces, server paths, internal state"
    # are not — none of these fields ever carry that, by construction
    # (worker._log_run only ever passes a node/gate name, a decision, a
    # duration or the short exception-message string already shown on the
    # SSE run_error event, never a traceback or prompt/response text).
    "run_started": frozenset({"mode"}),
    "node_done": frozenset({"node", "duration_s"}),
    "gate_opened": frozenset({"gate"}),
    "gate_decided": frozenset({"gate", "decision"}),
    "run_done": frozenset({"approved"}),
    "run_stopped": frozenset({"reason"}),
    # `error_detail` (the raw exception text) is NOT listed: admin-only, it
    # can name server paths or quote a provider's body (B2, DEC-254).
    "run_error": frozenset({"message", "error", "node"}),
    # DEC-426: one model call (agents/base.py). Which agent and how long; the
    # provider, model, tokens and waits are for the admin.
    "llm_call": frozenset({"agent", "duration_s"}),
    "allowance_spent": frozenset(),
    "allowance_refunded": frozenset(),
}


def _project(entry: dict) -> dict | None:
    """The user-safe view of one entry belonging to them, or None if its
    event type has no allowlist. Never includes `actor` — a user's own
    audit view doesn't need to say "admin" did something to their account
    differently from "the system" did; the admin's own unprojected view
    (`query()` directly) already carries it for anyone who needs that."""
    event = entry.get("event")
    allowed = _USER_VISIBLE_FIELDS.get(event)
    if allowed is None:
        return None
    fields = {k: v for k, v in (entry.get("fields") or {}).items() if k in allowed}
    return {"ts": entry["ts"], "kind": entry["kind"], "event": event,
            "run_id": entry.get("run_id"), "fields": fields}


def for_user(profile_id: str, *, kind: str | None = None, run_id: str | None = None,
             since: str | None = None, cursor: str | None = None, limit: int | None = 100) -> dict:
    """`GET /api/logs/mine`'s data: this account's own entries, projected.

    Filters, then projects — so a page can come back shorter than `limit`
    even when more of this account's entries exist, if some of them are of
    an event type with no user-visible fields. Acceptable for Stage 0 at
    this scale (the admin route, which never projects, is the exhaustive
    view); a client that wants every page filled exactly would need a
    continuation loop, not assumed here. `limit=None` (in-process only) is
    every entry: `/me/export` asked for 10,000 and silently got MAX_LIMIT.
    """
    result = query(kind, profile_id=profile_id, run_id=run_id, since=since,
                    cursor=cursor, limit=limit)
    projected = [p for e in result["entries"] if (p := _project(e)) is not None]
    return {"entries": projected, "next_cursor": result["next_cursor"]}
