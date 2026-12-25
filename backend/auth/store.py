"""
Access requests and issued tokens — pure file I/O, no FastAPI import.

Two tables in `config.KB_AUTH_DIR / "accounts.db"` (git-ignored, see .gitignore;
opened through `backend/auth/db.py`):

    requests  {id, kind, identifier, note, status, created, resolved, token_id}
    tokens    {id, token_hash, token_prefix, identifier, profile_id, role, runs_remaining,
               created, request_id}
              (+ last_used_at, expires_at, revoked_at, revoked_by: stored, unread until B3;
              runs_allowed: every run given so far, NULL = unknown, admin lists only, DEC-405)

They were `requests.json` / `tokens.json` until batch B1 of
`backend/user_admin_batches.md`; the JSON files are imported once and left
untouched as the rollback (`db._import_json`). Every function below keeps its
name, arguments and returned keys.

`kind` on a request is "signup" (default — mints a token + a profile) or
"topup" (an authenticated top-up on an existing token; see
create_topup_request). `profile_id` on a token is the account key — see
`backend/auth/profiles.py` for the third store this module now calls into
(the `profiles` table), which is what lets a re-issued token still resolve to
the same account instead of splitting it in two.

Tokens are stored as SHA-256 hashes since batch B2 (S2, `backend/auth/crypto.py`).
The raw value exists in exactly two places: the `approve_request` return value,
shown to the admin once, and the holder's own copy. A copied `accounts.db`
signs nobody in. (It replaced a deliberate plaintext choice made when this was
a single-user internal tool, before the deploy made it public.)

**Password accounts (batch B5).** A sign-up may carry a password
(`register_password_request`); approval then creates the account, a credit
token whose raw value is thrown away (credit still lives on a token row,
DEC-209), and moves the password into `user_credentials`
(`backend/auth/user_accounts.py`). `user_login` verifies the password and
opens a `us_` session; `check_token` resolves such a session to the account's
newest live token (`token_for_profile`), so every route, the run registry, the
quota and the 403 attribution work unchanged. No live token, no session.

Every read-modify-write runs inside `db.transaction()` (`BEGIN IMMEDIATE`).
That replaced the module `_LOCK`, which only serialised threads of one process;
the database lock also holds against a second process (the admin CLI). A
nested call joins the outer transaction, so an approval - profile, token and
request together - commits as one unit or not at all.
"""

from __future__ import annotations

import base64
import logging
import unicodedata
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import config
from backend.auth import admins, crypto, db, profiles, user_accounts

log = logging.getLogger("backend")

# The admin identity is synthesised from config.ADMIN_TOKEN and never persisted,
# so it has no row in `tokens` to key off. This sentinel stands in for one.
ADMIN_TOKEN_ID = "__admin__"
# Same treatment, same reason: the admin account has no `profiles` row
# either. A fixed sentinel, not profiles.get_or_create_profile("admin") -
# "admin" is reserved there precisely so no typed identifier can collide with
# this one (backend/auth/profiles.RESERVED).
ADMIN_PROFILE_ID = "p-__admin__"

# Floor on the open request-access route (it takes no auth, so anyone who can
# reach the port can append to disk).
MAX_IDENTIFIER = 64
MAX_NOTE = 500
MAX_PENDING = 100
# Top-ups have their own room (#146.1): one shared cap let a burst of
# anonymous sign-ups stop every signed-in account asking for more runs.
MAX_PENDING_TOPUPS = 100

# Batch B3 (S11). Defaults chosen so nothing changes until the owner decides
# (backend/user_admin_batches.md B3; context/decisions.md D3):
# - TOKEN_TTL_DAYS: lifetime stamped on a token at approval. None = never
#   expires, which is how every token has behaved so far. Expiry is still
#   honoured whenever a row carries `expires_at` (set by hand or a later batch).
# - LAST_USED_RESOLUTION_SECONDS: `last_used_at` moves at most this often, so a
#   signed-in browser (every request, plus the run stream's reconnects) does not
#   turn every read into a database write.
TOKEN_TTL_DAYS: int | None = None
LAST_USED_RESOLUTION_SECONDS = 300


class AuthError(Exception):
    """A rejected auth operation. Routes translate this into an HTTP status."""


class NoSuchRequest(AuthError):
    """An unknown request id: 404 at the routes, not 409 (bugs_audit_fixed #63
    "also noted", DEC-297). Still an AuthError, so any caller catching that is
    unchanged."""


class DuplicatePending(AuthError):
    """A token-only request for a name that already has one waiting. Its own
    type so an open route can tell it apart from an input error (spec §13.6)."""


class QueueFull(AuthError):
    """MAX_PENDING requests are waiting. Says nothing about any name: 503."""


class NotFound(AuthError):
    """The token or account named by id does not exist: 404 on an admin route
    (B7 §7.9). Still an AuthError, so the CLI's one `except` keeps working."""


class BadInput(AuthError):
    """A filter, cursor or amount the caller typed is not valid: 400 (B7)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: str) -> datetime | None:
    """An ISO timestamp as an aware UTC datetime, or None if it cannot be read.
    A naive value is taken as UTC (every writer here writes UTC)."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _refusal(row) -> str | None:
    """Why a found token may not sign in, or None if it may (S11).

    "revoked" when `revoked_at` is set; "expired" when `expires_at` is now or
    past. An `expires_at` that will not parse refuses too ("expired", logged):
    fail closed, never a 500 and never a quietly immortal token.
    """
    if row["revoked_at"]:
        return "revoked"
    if row["expires_at"]:
        until = _parse_ts(row["expires_at"])
        if until is None:
            log.warning("token %s has an unreadable expires_at %r; refusing it",
                        row["id"], row["expires_at"])
            return "expired"
        if datetime.now(timezone.utc) >= until:
            return "expired"
    return None


# Column lists in the exact key order the JSON records had, so a returned dict
# is shaped as before. The four B3 columns on `tokens` are deliberately left out:
# nothing returns them until something reads them.
_REQUEST_COLUMNS = "id, kind, identifier, note, status, created, resolved, token_id"
# No `token`: since schema 2 (B2) the raw value is never stored, and no row
# read back carries the hash or prefix either - a returned token dict cannot
# leak a credential by construction (pattern P4: one choke point strips secrets).
_TOKEN_COLUMNS = "id, identifier, profile_id, role, runs_remaining, created, request_id"


def _request_row(conn: sqlite3.Connection, request_id: str) -> dict | None:
    row = conn.execute(f"SELECT {_REQUEST_COLUMNS} FROM requests WHERE id = ?",
                       (request_id,)).fetchone()
    return dict(row) if row else None


def _token_row(conn: sqlite3.Connection, token_id: str) -> dict | None:
    row = conn.execute(f"SELECT {_TOKEN_COLUMNS} FROM tokens WHERE id = ?",
                       (token_id,)).fetchone()
    return dict(row) if row else None


def _insert_request(conn: sqlite3.Connection, record: dict) -> None:
    conn.execute(f"INSERT INTO requests ({_REQUEST_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (record["id"], record["kind"], record["identifier"], record["note"],
                  record["status"], record["created"], record["resolved"], record["token_id"]))


def _pending(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(f"SELECT {_REQUEST_COLUMNS} FROM requests WHERE status = 'pending'")
    return [dict(r) for r in rows]


def _count_kind(pending: list[dict], kind: str) -> int:
    """Pending rows of one kind; a row queued before `kind` existed is a
    sign-up, as approval treats it. Each kind has its own cap (#146.1)."""
    return sum(1 for r in pending if (r.get("kind") or "signup") == kind)


# --- access requests ---------------------------------------------------------
def _queue_key(identifier: str) -> str:
    """The pending-duplicate key for one queued name.

    `normalise_identifier` where it applies, and a case-folded fallback for a
    row it refuses. Only pending rows written *before* create_request started
    normalising can be in that state; without the fallback they would stop
    de-duplicating against anything at all, which is the opposite of the fix.
    """
    try:
        return profiles.normalise_identifier(identifier)
    except profiles.ProfileError:
        return " ".join((identifier or "").split()).casefold()


def create_request(identifier: str, note: str = "") -> dict:
    """Queue one access request. Raises AuthError on invalid or duplicate input.

    The account's own identity rule is applied **here**, at the queue
    (bugs_audit_fixed.md #68 item 2), not only at approval. `profiles.py`
    says a reserved or ':'-containing name is "rejected at normalisation so
    none of these can ever be queued"; it wasn't true - this function never
    called `normalise_identifier`, so `admin`, `ＡＤＭＩＮ`, `a:b` and a name
    that only passes the length check before casefolding (40x"ß" measures 40
    raw and 80 folded) all queued happily and were refused with a 409 at
    approval, after a person had been told their request was in.

    The raw length check stays in front of it: this route takes no auth, so
    the cheap bound on the typed string runs before any NFKC work, and the
    normalised check below then catches what folding expands.

    Deliberately NOT checked here: whether the name already *has* an account
    or an issued token. That stays at approval (`_name_held_by_a_token`,
    #68 item 1), because answering it on an open, unauthenticated route would
    tell the world which names are registered.
    """
    identifier = (identifier or "").strip()
    note = (note or "").strip()
    if not identifier:
        raise AuthError("A name is required.")
    if len(identifier) > MAX_IDENTIFIER:
        raise AuthError(f"Name must be {MAX_IDENTIFIER} characters or fewer.")
    if len(note) > MAX_NOTE:
        raise AuthError(f"Note must be {MAX_NOTE} characters or fewer.")
    try:
        identifier_norm = profiles.normalise_identifier(identifier)
    except profiles.ProfileError as exc:
        # Same text the approval path already surfaces for these names - the
        # caller just gets it now instead of after a wait for review.
        raise AuthError(str(exc)) from exc

    with db.transaction() as conn:
        pending = _pending(conn)
        if _count_kind(pending, "signup") >= MAX_PENDING:
            raise QueueFull("Too many requests are already waiting for review.")
        # On the normalised key, not .lower(): "Jane Doe" and "jane  doe" are
        # one account, so they must be one pending request. Compared in Python,
        # not SQL: `_queue_key`'s fallback for pre-rule rows has no SQL form.
        # Token-only rows only (B5 review): counting a pending PASSWORD
        # sign-up here would let this open route reveal the names
        # `/user/register` keeps behind its generic answer. Not top-ups either:
        # a waiting one proves that the name has an account.
        with_password = user_accounts.request_ids_with_password(conn)
        if any(r["id"] not in with_password and r.get("kind") != "topup" and _queue_key(r.get("identifier", "")) == identifier_norm
               for r in pending):
            raise DuplicatePending("A request from that name is already awaiting review.")

        record = {
            "id": uuid.uuid4().hex[:8],
            "kind": "signup",
            "identifier": identifier,
            "note": note,
            "status": "pending",
            "created": _now(),
            "resolved": None,
            "token_id": None,
        }
        _insert_request(conn, record)
        return record


def register_password_request(identifier: str, password: str, note: str = "") -> dict:
    """Queue a sign-up that carries a password (B5, U1/U4/T1: one queue).

    Never signs in (U4): the account exists only once an admin approves it.
    The caller answers every success the same (`200 pending`), so this must
    not depend on whether the name is free, already pending or already an
    account (spec §4, §13.5, §13.7):
    - no duplicate check at all: each claimant stays a visible row, and
      approval's own 409 stops a second account for one name. A first-come
      claimant cannot silently hold a name against the real person;
    - the password is hashed (one full KDF) before anything else touches the
      database, whatever the name.
    Raises AuthError only for what the typed strings alone decide (length,
    reserved name, charset, password policy), and QueueFull when MAX_PENDING
    requests are waiting. Returns the request record (no password, no hash).
    """
    identifier = (identifier or "").strip()
    note = (note or "").strip()
    if not identifier:
        raise AuthError("A name is required.")
    if len(identifier) > MAX_IDENTIFIER:
        raise AuthError(f"Name must be {MAX_IDENTIFIER} characters or fewer.")
    if len(note) > MAX_NOTE:
        raise AuthError(f"Note must be {MAX_NOTE} characters or fewer.")
    try:
        identifier_norm = profiles.normalise_identifier(identifier)
        user_accounts.check_new_name(identifier_norm)
    except (profiles.ProfileError, user_accounts.AccountError) as exc:
        raise AuthError(str(exc)) from exc
    try:
        pw_hash = crypto.hash_password(password)
    except crypto.PasswordError as exc:
        raise AuthError(str(exc)) from exc
    with db.transaction() as conn:
        if _count_kind(_pending(conn), "signup") >= MAX_PENDING:
            raise QueueFull("Too many requests are already waiting for review.")
        record = {
            "id": uuid.uuid4().hex[:8],
            "kind": "signup",
            "identifier": identifier,
            "note": note,
            "status": "pending",
            "created": _now(),
            "resolved": None,
            "token_id": None,
        }
        _insert_request(conn, record)
        user_accounts.stash_request_password(conn, record["id"], pw_hash)
        return record


def create_topup_request(identity: dict, note: str = "") -> dict:
    """Queue a request for more runs on an EXISTING, already-authenticated
    account - never a fresh signup under a typed name.

    This is the fix for the re-issue/takeover path (October scoping §5 items
    1 and 4): `identity["token_id"]` is resolved from the caller's own bearer
    token, not from free text, so the request can only ever top up the
    account that is already theirs. approve_request() below recognises
    `kind == "topup"` and adds to that token's own `runs_remaining` instead of
    minting a second token for the same person.
    """
    note = (note or "").strip()
    # The admin has no `tokens` row and no allowance to add to, so its
    # top-up could only ever be approved into a 409 ("That account no longer
    # exists") while holding a MAX_PENDING slot (#70 item 3). Refused at the
    # door, in the store rather than the route, so every caller of this
    # function gets the same answer - approve_request's own "no such account"
    # check stays as the backstop for a token deleted after queueing.
    if identity.get("token_id") == ADMIN_TOKEN_ID:
        raise AuthError("The admin account has no run limit.")
    if len(note) > MAX_NOTE:
        raise AuthError(f"Note must be {MAX_NOTE} characters or fewer.")
    with db.transaction() as conn:
        if user_accounts.is_closing(identity.get("profile_id")):
            raise AuthError(user_accounts.CLOSING)   # signed in before its delete (DEC-402)
        pending = _pending(conn)
        if _count_kind(pending, "topup") >= MAX_PENDING_TOPUPS:
            raise AuthError("Too many requests are already waiting for review.")
        if any(r.get("kind") == "topup" and r.get("token_id") == identity["token_id"]
               for r in pending):
            raise AuthError("A top-up request for your account is already awaiting review.")

        record = {
            "id": uuid.uuid4().hex[:8],
            "kind": "topup",
            "identifier": identity["identifier"],
            "note": note,
            "status": "pending",
            "created": _now(),
            "resolved": None,
            # Set at creation, not at approval - this is what makes it a
            # top-up for a known account rather than a signup that mints one.
            "token_id": identity["token_id"],
        }
        _insert_request(conn, record)
        return record


def list_requests() -> list[dict]:
    """Every request, newest first — pending AND resolved.

    The admin UI splits on `status` itself and renders a resolved table, so
    filtering here would silently empty half that screen.
    """
    # `rowid` ASC breaks ties the way the old stable Python sort did: equal
    # `created` strings keep insertion order (the import keeps file order).
    # One snapshot (B7 §7.5): an approval committing between the two reads
    # would otherwise show a pending password sign-up as token-only.
    with db.snapshot() as conn:
        rows = [dict(r) for r in conn.execute(f"SELECT {_REQUEST_COLUMNS} FROM requests "
                                              "ORDER BY created DESC, rowid ASC")]
        with_password = user_accounts.request_ids_with_password(conn)
    # B5, admin view only (never in `_REQUEST_COLUMNS`, whose 8 keys are
    # pinned): whether a sign-up carries a password (approving it makes a
    # password account, no token to hand over), and how many OTHER pending
    # sign-ups claim the same name - password sign-ups are not de-duplicated
    # (spec §13.5), so the admin sees every claimant and picks one.
    pending_keys: dict[str, int] = {}
    for r in rows:
        if r["status"] == "pending" and r["kind"] == "signup":
            k = _queue_key(r["identifier"])
            pending_keys[k] = pending_keys.get(k, 0) + 1
    for r in rows:
        r["has_password"] = r["id"] in with_password
        same = 0
        if r["status"] == "pending" and r["kind"] == "signup":
            same = pending_keys.get(_queue_key(r["identifier"]), 1) - 1
        r["same_name_pending"] = same
    return rows


def _resolve(conn: sqlite3.Connection, request_id: str, status: str,
             token_id: str | None = None) -> dict:
    """Flip one pending request to a terminal status. Caller holds a
    `db.transaction()` and passes its connection.

    `token_id` is only ever *set* here, never cleared (bugs_audit_fixed.md
    #70 item 2). A top-up carries its account's `token_id` from the moment it
    is created - that is the whole difference between a top-up and a signup -
    and rejecting one used to pass `token_id=None` straight into the record,
    erasing the request's only link to the account it was for. The `reject`
    route then had nothing left to attribute its audit entry to, so that
    account's own `/logs/mine` never showed the rejection although approvals
    showed. A rejected *signup* still ends with `token_id: None`, because it
    never had one - no account exists to point at.
    """
    record = _request_row(conn, request_id)
    if record is None:
        raise NoSuchRequest("No such request.")
    if record.get("status") != "pending":
        # Guards a double-clicked Approve: without it, the second click
        # would mint a second token for the same request.
        raise AuthError(f"That request was already {record['status']}.")
    record["status"] = status
    record["resolved"] = _now()
    record["token_id"] = token_id or record.get("token_id")
    # B8 (S14): the flip is guarded on the row still being pending, in the
    # same transaction that wrote the credential. `BEGIN IMMEDIATE` already
    # serialises writers, so this cannot fire today; if it ever does (a
    # writer outside `db.transaction()`), the raise rolls the credential back
    # instead of minting it onto a request someone else already decided.
    cur = conn.execute("UPDATE requests SET status = ?, resolved = ?, token_id = ? "
                       "WHERE id = ? AND status = 'pending'",
                       (record["status"], record["resolved"], record["token_id"], request_id))
    if cur.rowcount != 1:
        raise AuthError("That request was decided by someone else just now.")
    return record


def _name_held_by_a_token(conn: sqlite3.Connection, identifier: str) -> bool:
    """True if any issued token's identifier normalises to the same account key.

    The gap this closes (backend/bugs.md #68 item 1): a token issued before
    profiles existed is backfilled by name on its next use. Approving a
    same-normalised name in between ("Jane" -> "JANE") would pass
    create_profile, and the legacy holder's backfill would then attach to the
    newcomer's profile - two people, one account. Checking every token makes
    approval refuse whether or not that backfill has happened yet. Caller
    holds a `db.transaction()`.
    """
    try:
        wanted = profiles.normalise_identifier(identifier)
    except profiles.ProfileError:
        return False  # create_profile refuses it with the real reason
    for tok in conn.execute("SELECT identifier FROM tokens"):
        try:
            if profiles.normalise_identifier(tok["identifier"] or "") == wanted:
                return True
        except profiles.ProfileError:
            continue  # a pre-rule name can't equal a name that passes the rule
    return False


def approve_request(request_id: str, before_commit=None) -> dict:
    """Approve a request.

    Three shapes, by `kind` and whether the sign-up carried a password:
    - **signup** (default, incl. every request queued before this field
      existed): mints a brand-new token AND a brand-new profile. Raises
      AuthError (-> 409 at the route) when the identifier already has a
      profile or is held by any issued token — the identifier-takeover fix (October scoping §5 item 1): a
      typed name that collides with an existing account must be refused, not
      silently attached to it. Returns the token record INCLUDING the raw
      `token` — the only time it is ever returned; the admin UI shows it once
      for copy/paste hand-off.
    - **topup** (from create_topup_request): mints nothing. Adds one
      allowance to the SAME token the caller was already authenticated with,
      so "request more runs" can never split one account across two tokens
      (October scoping §5 item 4). Returns that token's record, token
      withheld — the caller already has it.
    - **password signup** (B5, `register_password_request`): as signup, but
      the token is only the credit holder and its raw value is dropped; the
      password moves into `user_credentials`. Returns `{ok, status:
      "approved", password_account: true, id, identifier, profile_id,
      runs_remaining}` (spec §13.14), no `token`.

    One transaction for the whole approval. Before B1 a signup was three
    separate file writes (profile, token, request); a crash between them left
    a profile with no token, or a token on a request still marked pending, and
    a retried approval could mint a second token. Now any raise below - the
    409s included - rolls back every row this call wrote.

    `before_commit(result)`, if given, runs inside the transaction on every
    path, after the rows are written (B8): the route's and the CLI's
    must-succeed `request_approved` line. A raise there rolls the approval
    back, so a token is never handed out unaudited.
    """
    def done(result: dict) -> dict:
        if before_commit is not None:
            before_commit(result)
        return result

    with db.transaction() as conn:
        match = _request_row(conn, request_id)
        if match is None:
            raise NoSuchRequest("No such request.")
        if match.get("status") != "pending":
            raise AuthError(f"That request was already {match['status']}.")

        if match.get("kind") == "topup":
            tok = _token_row(conn, match["token_id"]) if match.get("token_id") else None
            if tok is None:
                raise AuthError("That account no longer exists.")
            # A top-up onto a dead credential would add runs nobody can spend
            # (its holder gets 401 everywhere) and mark the request approved.
            state = conn.execute("SELECT id, revoked_at, expires_at FROM tokens WHERE id = ?",
                                 (tok["id"],)).fetchone()
            refusal = _refusal(state)
            if refusal is not None:
                # One live rule (B7 `_is_live`, legacy rows included): an
                # expired sibling is not live (B11 check).
                live = [t["id"] for t in _account_tokens(conn, tok.get("profile_id"))
                        if _is_live(t) and t["id"] != tok["id"]]
                if live:
                    raise AuthError(f"That account's token is {refusal}; its live token is "
                                    f"{live[0]}. Reject this request and ask for a new one.")
                if refusal == "expired":
                    # A reissue would end the account's password; a fresh token
                    # keeps it (issue_token), and the request moves either way.
                    raise AuthError("That account's token has expired. Issue it a new token in "
                                    "Tokens (keeps its password); this request moves to the new "
                                    "token and can be approved then.")
                raise AuthError(f"That account's token is {refusal}. Reissue it in Tokens "
                                f"(or `admin_cli reissue {tok['id']}`); this request moves to the new token "
                                "and can be approved then.")
            tok["runs_remaining"] = (tok.get("runs_remaining") or 0) + config.DEFAULT_RUN_ALLOWANCE
            # The console's typo guard holds on this door too (B7 §7.7).
            if tok["runs_remaining"] > MAX_RUNS_BALANCE:
                raise AuthError(f"That would take this account past {MAX_RUNS_BALANCE} runs.")
            # NULL + n is NULL in SQL: an unknown total stays unknown.
            conn.execute("UPDATE tokens SET runs_remaining = ?, runs_allowed = runs_allowed + ? "
                         "WHERE id = ?",
                         (tok["runs_remaining"], config.DEFAULT_RUN_ALLOWANCE, tok["id"]))
            _resolve(conn, request_id, "approved", token_id=tok["id"])
            return done({k: v for k, v in tok.items() if k != "token"})

        # B5: a sign-up that carried a password. Taken (and so removed from
        # request_passwords) inside this transaction: any raise below rolls
        # the removal back with everything else.
        pw_hash = user_accounts.take_request_password(conn, request_id)

        # A legacy token has no `profiles` row until it's next used, so
        # create_profile alone can't see it - check every token too (#68 item 1).
        if _name_held_by_a_token(conn, match["identifier"]):
            raise AuthError("An account already exists for that name.")
        try:
            profile_id = profiles.create_profile(match["identifier"])
        except profiles.ProfileError as exc:
            raise AuthError(str(exc)) from exc

        record = {
            "id": f"t-{uuid.uuid4().hex[:8]}",
            "token": secrets.token_urlsafe(32),
            "identifier": match["identifier"],
            "profile_id": profile_id,
            "role": "user",
            "runs_remaining": config.DEFAULT_RUN_ALLOWANCE,
            "created": _now(),
            "request_id": request_id,
        }
        # The raw token goes into the returned record (shown to the admin once)
        # and nowhere else: the row stores its hash and a display prefix (S2).
        _insert_token(conn, record, record["runs_remaining"])
        _resolve(conn, request_id, "approved", token_id=record["id"])
        if pw_hash is None:
            return done(record)
        # A password account: the token row is only the credit holder. Its raw
        # value is dropped here, never returned or shown (spec §2): the person
        # signs in with the password they chose. Shape per spec §13.14; a
        # token-only approval above keeps its pinned shape.
        user_accounts.install_credential(conn, profile_id, pw_hash)
        return done({"ok": True, "status": "approved", "password_account": True,
                     "id": record["id"], "identifier": record["identifier"],
                     "profile_id": profile_id, "runs_remaining": record["runs_remaining"]})


def _insert_token(conn: sqlite3.Connection, record: dict, runs_allowed: int | None) -> None:
    """Store a freshly minted token row: its hash and display prefix, never
    the raw value (S2). `expires_at` is stamped from TOKEN_TTL_DAYS (NULL while
    that is None, DEC-206); it and `runs_allowed` are columns, not keys of
    `record`, so the caller's returned shape does not change. Shared by
    approval, direct issue and reissue."""
    expires_at = (None if TOKEN_TTL_DAYS is None else
                  (datetime.now(timezone.utc) + timedelta(days=TOKEN_TTL_DAYS)).isoformat())
    conn.execute("INSERT INTO tokens (id, token_hash, token_prefix, identifier, profile_id, "
                 "role, runs_remaining, created, request_id, expires_at, runs_allowed) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (record["id"], crypto.hash_secret(record["token"]),
                  crypto.token_prefix(record["token"]), record["identifier"],
                  record["profile_id"], record["role"], record["runs_remaining"],
                  record["created"], record["request_id"], expires_at, runs_allowed))


def reject_request(request_id: str) -> dict:
    with db.transaction() as conn:
        record = _resolve(conn, request_id, "rejected")
        # A rejected sign-up's password hash has no reason to stay (spec §13.3).
        user_accounts.drop_request_password(conn, request_id)
        return record


def profile_id_for_token(token_id: str | None) -> str | None:
    """The account a `token_id` belongs to, or None if it names no token.

    For audit attribution only (`routes/auth.py`'s `reject`): an entry about
    a decision on someone's request has to name that account, the same way
    `request_approved` already does, or it never reaches their own
    `/logs/mine` (bugs_audit_fixed.md #70 item 2). Never a permission check -
    `Scope` is still the only way a route reaches profile-keyed storage.

    `ADMIN_TOKEN_ID` maps to the admin's own sentinel profile, which has no
    `tokens` row to find (#70 item 3 is the separate matter of such a
    top-up being queueable at all).
    """
    if not token_id:
        return None
    if token_id == ADMIN_TOKEN_ID:
        return ADMIN_PROFILE_ID
    with db.reading() as conn:
        row = conn.execute("SELECT profile_id FROM tokens WHERE id = ?", (token_id,)).fetchone()
    return row["profile_id"] if row else None


# --- tokens ------------------------------------------------------------------
def _admin_identity() -> dict:
    return {
        "id": ADMIN_TOKEN_ID,
        "identifier": "admin",
        "role": "admin",
        "runs_remaining": None,  # the frontend hides the runs-left pill on None
        "profile_id": ADMIN_PROFILE_ID,
    }


def _with_profile_id(record: dict) -> dict | None:
    """Backfill `profile_id` onto a token issued before this field existed.
    None if the token's row is gone: its account was deleted a moment ago, and
    a backfill would bring that name back as a new account (DEC-402).

    Looked up via get_or_create_profile, not minted via create_profile: the
    identifier here is the one already attached to an approved token, never
    typed input fresh off a request, so the 409-on-collision guard that
    create_profile enforces at approval time doesn't apply - there is nothing
    for this identifier to collide with except the profile it already owns.

    The typed-name rule is NEWER than some issued tokens, so normalising one
    can fail. That is not a reason to refuse a credential this file itself
    says is valid - see the fallback below (#70 item 1).
    """
    if record.get("profile_id"):
        return record
    identifier = record.get("identifier", "")
    # One transaction: the profile row and the token's link to it land
    # together. The `profile_id IS NULL` guard keeps a concurrent backfill of
    # the same token (two requests at once) from overwriting the first answer.
    with db.transaction() as conn:
        current = conn.execute("SELECT profile_id FROM tokens WHERE id = ?",
                               (record["id"],)).fetchone()
        if current is None:
            return None
        if current["profile_id"]:
            return {**record, "profile_id": current["profile_id"]}
        profile_id = _backfill_profile(record, identifier)
        conn.execute("UPDATE tokens SET profile_id = ? WHERE id = ? AND profile_id IS NULL",
                     (profile_id, record["id"]))
    return {**record, "profile_id": profile_id}


def _backfill_profile(record: dict, identifier: str) -> str:
    """The account a legacy token belongs to (see _with_profile_id)."""
    try:
        return profiles.get_or_create_profile(identifier)
    except profiles.ProfileError as exc:
        # This token is KNOWN and already approved, so the only two options
        # are "give it an account" or "lock its holder out". Before this, the
        # ProfileError escaped resolve_token uncaught and every request
        # carrying the token - login, any Authorization route, the ?token=
        # SSE stream - was a 500, while deps.py promises 401 for an UNKNOWN
        # token and this one is not unknown: runs, CV and entries all
        # unreachable, with nothing on screen explaining why.
        #
        # Reachable for any token approved before normalise_identifier
        # existed whose name is reserved, holds ':', or casefolds past
        # MAX_IDENTIFIER (create_request measures the raw string, so 40x"ss"
        # queues and then doubles in length). Keyed on the token's own id,
        # which never changes, so the account is stable and this runs once.
        profile_id = profiles.get_or_create_system_profile(f"legacy:{record['id']}",
                                                           identifier)
        log.warning("token %s has an identifier the current rule rejects (%s); "
                    "kept its own account as %s under a system key",
                    record["id"], exc, profile_id)
        return profile_id


def resolve_token(raw: str | None) -> dict | None:
    """Map a raw bearer token to its record, or None if it may not sign in.

    Unknown, revoked and expired all answer None, so every door - the
    Authorization header, the run stream's `?token=`, login, the 403
    attribution handler - refuses them alike, and deps.py answers the same
    byte-identical 401 for all three (pinned by
    `test_every_401_reads_the_same_so_a_caller_learns_nothing`). The reason is
    available from `check_token` for an audit line, never for the response.
    """
    return check_token(raw)[0]


def check_token(raw: str | None) -> tuple[dict | None, str | None]:
    """Map a raw bearer token to its record, or None if unknown.

    ADMIN_TOKEN is checked first and only when non-empty, so an unset
    ADMIN_TOKEN can never be matched by an empty/missing header.
    """
    if not raw:
        return None, "unknown"
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str, which
    # made a pasted "é" a 500 at every door instead of a 401 (bugs_audit_fixed.md #63 item 1).
    given = raw.encode("utf-8", "surrogatepass")  # a lone surrogate is a 401 too, not a 500
    if config.ADMIN_TOKEN and secrets.compare_digest(given, config.ADMIN_TOKEN.encode("utf-8")):
        return _admin_identity(), None
    # An admin session from `POST /api/admin/login` (B4). Its own table, so a
    # user token can never resolve as an admin or the reverse (S10). It acts as
    # the one admin account (ADMIN_TOKEN_ID / ADMIN_PROFILE_ID: unlimited runs,
    # admin routes); only `identifier` names which admin, for audit/display.
    session, why = admins.resolve_session(raw)
    if session is not None:
        return {**_admin_identity(), "identifier": session["username"]}, None
    if why == "expired":
        return None, "expired"
    # A user session from `POST /api/user/login` (B5). Only `us_` values are
    # looked up; one that matches no session falls through to the token
    # lookup below, so a token that happens to start with `us_` still works.
    if user_accounts.is_session_value(raw):
        user_session, why = user_accounts.resolve_session(raw)
        if user_session is not None:
            row = token_for_profile(user_session["profile_id"])
            if row is None:
                # The account's credit token is revoked or expired: password
                # access ends with it (T10), same single 401.
                return None, "no_live_token"
            _touch(row["id"], row["last_used_at"])
            record = {k: row[k] for k in _TOKEN_COLUMNS.split(", ")}
            # Two extra keys for /user/me only; identity_of never copies them.
            return {**record, "via": "session",
                    "session_expires_at": user_session["expires_at"]}, None
        if why == "expired":
            return None, "expired"
    # Looked up by the hash of what was presented (B2, S2). An indexed lookup
    # on a hash is safe where one on the raw secret was not: its timing can
    # only reveal something about a SHA-256 output, never about a token.
    # compare_digest on the two hashes afterwards is belt and braces against a
    # collation or affinity surprise in the WHERE clause. The admin check above
    # runs before the database is opened at all, so a damaged auth store still
    # lets the admin in (DEC-102).
    wanted = crypto.hash_secret(raw)
    with db.reading() as conn:
        row = conn.execute(f"SELECT {_TOKEN_COLUMNS}, token_hash, revoked_at, expires_at, "
                           "last_used_at FROM tokens WHERE token_hash = ?", (wanted,)).fetchone()
    if row is None or not secrets.compare_digest(row["token_hash"], wanted):
        return None, "unknown"
    # Before the legacy backfill: a dead token must not mint an account (S11).
    refusal = _refusal(row)
    if refusal is not None:
        return None, refusal
    _touch(row["id"], row["last_used_at"])
    record = {k: row[k] for k in _TOKEN_COLUMNS.split(", ")}
    record = _with_profile_id(record)
    return record, None if record is not None else "unknown"


def token_for_profile(profile_id: str | None) -> dict | None:
    """The account's newest token that may still sign in (neither revoked nor
    expired), or None. The credit holder behind a password session (spec §2,
    §13.2): several live tokens -> the newest wins. Returns `_TOKEN_COLUMNS`
    plus `revoked_at`, `expires_at`, `last_used_at`; never the hash."""
    if not profile_id:
        return None
    with db.reading() as conn:
        rows = conn.execute(f"SELECT {_TOKEN_COLUMNS}, revoked_at, expires_at, last_used_at "
                            "FROM tokens WHERE profile_id = ? ORDER BY created DESC, rowid DESC",
                            (profile_id,)).fetchall()
    for row in rows:
        if _refusal(row) is None:
            return dict(row)
    return None


def user_login(identifier: str, password: str,
               user_agent: str | None = None) -> tuple[dict | None, str | None]:
    """`(session, None)` for a correct name + password, else `(None, reason)` (B5, U1).

    The route answers every failure - unknown name, no password on the
    account, wrong password, a name that does not normalise, no live credit
    token - with the same 401; `reason` ("unknown" | "wrong_password" |
    "no_live_token" | "changed") goes only into the admin-only audit line. `crypto.check_password`
    runs one full KDF whether or not the name exists (S3), and the credit
    check comes after it, so the time taken says nothing either.

    Returns `{"session": <raw, shown once>, "expires_at", "identity"}`;
    `identity` is exactly what `/auth/me` answers for this session.
    """
    try:
        key = profiles.normalise_identifier(identifier)
    except profiles.ProfileError:
        key = None
    profile_id = None
    if key is not None:
        with db.reading() as conn:
            row = conn.execute("SELECT profile_id FROM profiles WHERE identifier_norm = ?",
                               (key,)).fetchone()
        profile_id = row["profile_id"] if row else None
    stored = user_accounts.password_hash(profile_id)
    if not crypto.check_password(password, stored) or stored is None:
        return None, ("unknown" if stored is None else "wrong_password")
    tok = token_for_profile(profile_id)
    if tok is None:
        return None, "no_live_token"
    opened = user_accounts.create_session(profile_id, stored, user_agent)
    if opened is None:
        return None, "changed"
    record = {k: tok[k] for k in _TOKEN_COLUMNS.split(", ")}
    return {"session": opened["session"], "expires_at": opened["expires_at"],
            "identity": identity_of(record)}, None


def _touch(token_id: str, last_used_at: str | None) -> None:
    """Move `last_used_at` to now, at most once per LAST_USED_RESOLUTION_SECONDS.

    Read-only callers pay nothing: the age is checked on the value already
    read, and the write is skipped unless it is due. The UPDATE re-checks the
    age itself, so two requests racing past the first check write once.
    A failure here (a busy or read-only database) is logged and swallowed:
    bookkeeping must never fail or delay a sign-in.
    """
    now = datetime.now(timezone.utc)
    last = _parse_ts(last_used_at) if last_used_at else None
    if last is not None and (now - last).total_seconds() < LAST_USED_RESOLUTION_SECONDS:
        return
    cutoff = (now - timedelta(seconds=LAST_USED_RESOLUTION_SECONDS)).isoformat()
    try:
        with db.transaction() as conn:
            conn.execute("UPDATE tokens SET last_used_at = ? WHERE id = ? "
                         "AND (last_used_at IS NULL OR last_used_at < ?)",
                         (now.isoformat(), token_id, cutoff))
    except sqlite3.Error as exc:
        log.warning("could not record last use of token %s: %s", token_id, exc)


def reissue_token(token_id: str, by: str, before_commit=None) -> dict:
    """A new token for the SAME account, replacing `token_id` (review 2026-11-22, DEC-221).

    Without this a revoke (or an expiry) was a permanent lockout: the holder
    gets 401 everywhere so cannot ask for more runs, a new signup under the same
    name is refused (the name is held, `_name_held_by_a_token`), and nothing
    else could mint a token onto an existing account.

    One transaction: mint a new token on the old one's `profile_id` (runs, CV,
    history, Build-Profile entries all stay attached), carry `runs_remaining`
    and `runs_allowed` over, and revoke the old token if it was still live. A
    legacy token with no `profile_id` is backfilled first, by the usual rule.
    Returns the new record INCLUDING the raw `token`, the only time it is shown, like an approval.

    `before_commit(record)`, if given, runs inside the transaction once the new
    row is written; a raise there rolls the whole reissue back. The console
    route passes its must-succeed audit write (B7 §7.4): a secret is never
    minted without its audit line.
    """
    if token_id == ADMIN_TOKEN_ID:
        raise AuthError("The admin token is set in the server's environment, not here.")
    with db.transaction() as conn:
        old = conn.execute(f"SELECT {_TOKEN_COLUMNS}, revoked_at, expires_at, runs_allowed "
                           "FROM tokens WHERE id = ?", (token_id,)).fetchone()
        if old is None:
            raise NotFound("No such token.")
        old = dict(old)
        runs_allowed = old.pop("runs_allowed")
        profile_id = old["profile_id"] or _backfill_profile(old, old["identifier"])
        # A dead token whose account already has a live one was most likely
        # reissued before: a second reissue would mint another live token with
        # 0 runs while the first replacement (holding the runs) stays live and
        # unhanded (review of the fixes, 2026-11-22). Point at the live one.
        # "Dead" is revoked OR expired (B7 §7.6): an expired, never-revoked
        # token used to pass this guard and mint a second live token.
        if _refusal(old) is not None:
            live = [r["id"] for r in _account_tokens(conn, profile_id) if _is_live(r)
                    and r["id"] != token_id]
            if live:
                raise AuthError(f"Token {token_id} is already replaced: this account's live "
                                f"token is {live[0]}. Reissue that one if it was lost.")
        old.pop("revoked_at", None)
        old.pop("expires_at", None)
        # Replacing the credit row ends password access (spec §13.12, T10): a
        # password or session set up with a leaked token must not carry over
        # to the replacement. The new token's holder sets a new password.
        had_password = user_accounts.credential_exists(conn, profile_id)
        user_accounts.end_password_access(conn, profile_id)
        record = {
            "id": f"t-{uuid.uuid4().hex[:8]}",
            "token": secrets.token_urlsafe(32),
            "identifier": old["identifier"],
            "profile_id": profile_id,
            "role": old["role"] or "user",
            "runs_remaining": old["runs_remaining"] or 0,
            "created": _now(),
            "request_id": old["request_id"],
        }
        _insert_token(conn, record, runs_allowed)
        # A pending top-up names the old token; move it, or it could never be
        # approved again (the old token is dead) and would hold a MAX_PENDING slot.
        conn.execute("UPDATE requests SET token_id = ? WHERE kind = 'topup' AND status = 'pending' "
                     "AND token_id = ?", (record["id"], token_id))
        conn.execute("UPDATE tokens SET profile_id = COALESCE(profile_id, ?), runs_remaining = 0, "
                     # The total moved with the runs. Kept here it would read as "all used".
                     "runs_allowed = NULL, revoked_at = COALESCE(revoked_at, ?), revoked_by = COALESCE(revoked_by, ?) "
                     "WHERE id = ?", (profile_id, _now(), by, token_id))
        if before_commit is not None:
            before_commit(record)
        # Not a column: tells the caller a password was ended with the old row
        # (the console says so; DEC-269). Added after the hook, not stored.
        return {**record, "had_password": had_password}


# The listing columns: no secret is selected, not the hash, only the
# 6-character display prefix (B7 §3: one allowlist per row type). `rowid` is
# for ordering and the console's cursor only; `_listed` drops it.
_LIST_TOKEN_COLUMNS = ("id, token_prefix, identifier, profile_id, role, runs_remaining, created, "
                       "last_used_at, expires_at, revoked_at, revoked_by, runs_allowed")


def token_status(row) -> str:
    """`revoked` > `expired` > `used-up` > `active`, derived, never stored (B7
    §2, A16). `used-up` is `consume_run`'s own refusal: a user token with
    nothing left to spend. The admin is never used up."""
    refusal = _refusal(row)
    if refusal is not None:
        return refusal
    if row["role"] != "admin" and (row["runs_remaining"] or 0) <= 0:
        return "used-up"
    return "active"


def _is_live(row) -> bool:
    """One "live" rule for B7 (§7.6): a user token that may still sign in
    (neither revoked nor expired). Runs left do not matter: a used-up token is
    live, and is exactly what a grant tops up."""
    return _refusal(row) is None and (row["role"] or "user") == "user"


def _all_tokens(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(f"SELECT rowid AS _rowid, {_LIST_TOKEN_COLUMNS} "
                                          "FROM tokens ORDER BY created DESC, rowid DESC")]


def _account_tokens(conn: sqlite3.Connection, profile_id: str | None,
                    rows: list[dict] | None = None) -> list[dict]:
    """One account's tokens, newest first: its own rows, plus a legacy token
    (profile_id still NULL, never used since the import) whose name normalises
    to the account's - the same rule that token's backfill will apply, so it
    is listed, granted and guarded with its account, not only in the full
    listing. `rows` reuses an `_all_tokens` read already made."""
    if not profile_id:
        return []
    found = conn.execute("SELECT identifier_norm FROM profiles WHERE profile_id = ?",
                         (profile_id,)).fetchone()
    wanted = found["identifier_norm"] if found else None

    def mine(r: dict) -> bool:
        if r["profile_id"] == profile_id:
            return True
        if r["profile_id"] is None and wanted is not None:
            try:
                return profiles.normalise_identifier(r["identifier"] or "") == wanted
            except profiles.ProfileError:
                return False
        return False
    return [r for r in (rows if rows is not None else _all_tokens(conn)) if mine(r)]


def _listed(row: dict) -> dict:
    out = {k: v for k, v in row.items() if k != "_rowid"}
    out["status"] = token_status(row)
    return out


def list_tokens(profile_id: str | None = None) -> list[dict]:
    """Every token (or one account's), newest first, with a derived `status`
    (`active` | `used-up` | `revoked` | `expired`). No secret column is
    selected: not the hash, only the 6-character display prefix. For the admin
    CLI (`tokens`); the console's paged list is `token_page` below."""
    with db.reading() as conn:
        rows = _account_tokens(conn, profile_id) if profile_id else _all_tokens(conn)
    return [_listed(r) for r in rows]


def revoke_token(token_id: str, by: str) -> dict:
    """Revoke one token now (S11's storage half made usable). Returns its
    record (no secret). Raises AuthError if it does not exist or is already
    revoked - one guarded UPDATE, answered by rowcount, so two revokes of one
    token cannot both report success.

    Called by the admin console and the admin CLI. The holder's very next
    request is a 401, through `resolve_token`.
    """
    if token_id == ADMIN_TOKEN_ID:
        raise AuthError("The admin token is set in the server's environment, not here.")
    with db.transaction() as conn:
        cur = conn.execute("UPDATE tokens SET revoked_at = ?, revoked_by = ? "
                           "WHERE id = ? AND revoked_at IS NULL", (_now(), by, token_id))
        if cur.rowcount != 1:
            if _token_row(conn, token_id) is None:
                raise NotFound("No such token.")
            raise AuthError("That token is already revoked.")
        record = _token_row(conn, token_id)
        # A legacy token (profile_id still NULL) belongs to the account its name
        # normalises to, and that account can already hold a password (CLI
        # `user-passwd`'s unlinked case). Found, never created: a dead token
        # must not mint an account (S11). Stamped on the row, so the audit
        # line and a later issue see the same account (B7 fix check).
        if not record.get("profile_id"):
            try:
                found = profiles.profile_for(record.get("identifier") or "")
            except profiles.ProfileError:
                found = None
            if found:
                conn.execute("UPDATE tokens SET profile_id = COALESCE(profile_id, ?) WHERE id = ?",
                             (found, token_id))
                record["profile_id"] = found
        # A password dies with its credit row (spec §13.12, T10): without this a
        # later reissue would revive every session and a password the leaker set.
        record["had_password"] = user_accounts.credential_exists(conn, record.get("profile_id"))
        user_accounts.end_password_access(conn, record.get("profile_id"))
        return record


def _account_requests(conn: sqlite3.Connection, profile_id: str) -> set[str]:
    """The ids of one account's access requests: the ones its tokens came from
    or that top them up, and decided ones under its name. A PENDING one that is
    not linked may be another person's, so it is not counted."""
    found = conn.execute("SELECT identifier_norm FROM profiles WHERE profile_id = ?",
                         (profile_id,)).fetchone()
    token_ids = {t["id"] for t in _account_tokens(conn, profile_id)}
    made_by = {conn.execute("SELECT request_id FROM tokens WHERE id = ?", (t,)).fetchone()[0]
               for t in token_ids}
    return {r["id"] for r in conn.execute(f"SELECT {_REQUEST_COLUMNS} FROM requests")
            if r["id"] in made_by or r["token_id"] in token_ids
            or (found is not None and r["status"] != "pending"
                and _queue_key(r["identifier"]) == found["identifier_norm"])}


def account_ids(profile_id: str) -> tuple[set[str], set[str]]:
    """(profile id + token ids, request ids) of one account: every id under
    which files and log lines can name it."""
    with db.snapshot() as conn:
        return ({profile_id, *(t["id"] for t in _account_tokens(conn, profile_id))},
                _account_requests(conn, profile_id))


def delete_account(profile_id: str, before_commit) -> None:
    """Delete every sign-in row of one account, in one transaction: requests,
    tokens, password, sessions, saved state, the account itself (DEC-402).
    `before_commit` runs last, inside it; if it raises, nothing is deleted.
    NotFound if the account does not exist."""
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM profiles WHERE profile_id = ?",
                        (profile_id,)).fetchone() is None:
            raise NotFound("No such account.")
        conn.executemany("DELETE FROM requests WHERE id = ?",
                         [(r,) for r in _account_requests(conn, profile_id)])
        # `_account_tokens` includes a legacy token not linked yet: its next use
        # would bring the account's name back as a new account.
        token_ids = [t["id"] for t in _account_tokens(conn, profile_id)]
        # Tokens before the profile: that reference has no ON DELETE. The
        # password, sessions and saved state go with the profile row.
        conn.executemany("DELETE FROM tokens WHERE id = ?", [(t,) for t in token_ids])
        conn.execute("DELETE FROM profiles WHERE profile_id = ?", (profile_id,))
        before_commit()


def identity_of(record: dict) -> dict:
    """The exact shape the frontend reads from /auth/me, /auth/login.

    `profile_id` is new (2026-10-10, backend/bugs.md "2026-10-09 (design)"
    §1): the account key, stable across a re-issued token. `token_id` stays
    for audit only - do not key ownership off it (backend/runs/registry.py).
    """
    return {
        "identifier": record["identifier"],
        "role": record.get("role", "user"),
        "runs_remaining": record.get("runs_remaining"),
        "token_id": record["id"],
        "profile_id": record.get("profile_id"),
    }


def consume_run(token_id: str) -> bool:
    """Spend one run off a token. False (and no write) when nothing is left."""
    if token_id == ADMIN_TOKEN_ID:
        return True  # admin is unlimited and never decremented
    # The check and the spend are one statement: the WHERE clause is the
    # guard, `rowcount` the answer. Same result as the old read-check-write
    # under _LOCK; it also holds across processes now.
    with db.transaction() as conn:
        cur = conn.execute("UPDATE tokens SET runs_remaining = runs_remaining - 1 "
                           "WHERE id = ? AND COALESCE(runs_remaining, 0) > 0", (token_id,))
        return cur.rowcount == 1


def refund_run(token_id: str) -> str | None:
    """Give back a consumed run — used only when the run fails to start at all.

    To the same token while it is live. If it was revoked or reissued (or
    expired) meanwhile - a start can wait up to 15 s for the previous run -
    the run goes to the account's newest live token instead, so it is not
    lost on a dead one (#145.9). With no live token, the original row keeps
    it (a later reissue of a used-up token does not carry it, but nothing
    better exists). Returns the token id refunded, None for the admin."""
    if token_id == ADMIN_TOKEN_ID:
        return None
    with db.transaction() as conn:
        target = token_id
        row = conn.execute("SELECT * FROM tokens WHERE id = ?", (token_id,)).fetchone()
        if row is not None and not _is_live(row) and row["profile_id"]:
            for other in conn.execute("SELECT * FROM tokens WHERE profile_id = ? AND id != ? "
                                      "ORDER BY created DESC, rowid DESC",
                                      (row["profile_id"], token_id)):
                if _is_live(other):
                    target = other["id"]
                    break
        # The run was already counted when it was given, so the total stays. On
        # another token it may not have been: the total then only grows as far
        # as it must, so it never reads "4 left of 3".
        # (MAX with a NULL is NULL in SQLite: unknown stays unknown.)
        conn.execute("UPDATE tokens SET runs_remaining = COALESCE(runs_remaining, 0) + 1, "
                     "runs_allowed = MAX(runs_allowed, COALESCE(runs_remaining, 0) + 1) "
                     "WHERE id = ?", (target,))
        return target


# --- admin console (B7: A9-A18, A26, A27) ---------------------------------------
# Every function here is admin-only at its route; none returns a hash, a salt
# or `identifier_norm`. Raw tokens leave only `issue_token` and `reissue_token`.
# `runs_allowed` (schema 5, DEC-405) is beside `runs_remaining` in both lists:
# used = allowed - remaining. None = unknown, never guessed.
MAX_GRANT_RUNS = 50          # one grant or direct issue (temporary, owner_decisions T11)
MAX_RUNS_BALANCE = 10_000    # a typo guard on the spendable balance, not a quota
PAGE_DEFAULT = 50
PAGE_MAX = 200
REQUEST_STATUSES = ("pending", "approved", "rejected")
REQUEST_KINDS = ("signup", "topup")
TOKEN_STATUSES = ("active", "used-up", "revoked", "expired")


def _check_runs(runs) -> int:
    """1..MAX_GRANT_RUNS, a real integer: a bool, a string or a float is
    refused here too, for in-process callers the route's StrictInt never sees."""
    if isinstance(runs, bool) or not isinstance(runs, int) or not 1 <= runs <= MAX_GRANT_RUNS:
        raise BadInput(f"Runs must be a whole number from 1 to {MAX_GRANT_RUNS}.")
    return runs


def _folded(text: str | None) -> str:
    """One search form for both sides of a `q` match: NFKC (full-width letters
    become plain), whitespace runs collapsed, case-folded."""
    return " ".join(unicodedata.normalize("NFKC", text or "").split()).casefold()


def _clamp(limit) -> int:
    """A page size, clamped, never refused (B7 §7.7)."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = PAGE_DEFAULT
    return max(1, min(n, PAGE_MAX))


def _cursor_of(row: dict) -> str:
    raw = f"{row['created'] or ''}\x1f{row['_rowid']}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _position(cursor: str) -> tuple[str, int]:
    try:
        created, _, rowid = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8").partition("\x1f")
        return created, int(rowid)
    except (ValueError, UnicodeError) as exc:
        raise BadInput("That page cursor is not valid. Start from the first page.") from exc


def _paged(rows: list[dict], limit, cursor: str | None) -> tuple[list[dict], str | None]:
    """A keyset page over rows already sorted `(created, rowid)` newest first
    (B7 §7.11): stable while rows are added, unlike an offset. `next_cursor`
    only when more rows exist, so the last page is never an empty one."""
    size = _clamp(limit)
    if cursor:
        at = _position(cursor)
        rows = [r for r in rows if ((r["created"] or ""), r["_rowid"]) < at]
    page = rows[:size]
    return page, (_cursor_of(page[-1]) if len(rows) > size else None)


def filter_requests(status: str | None = None, kind: str | None = None) -> list[dict]:
    """`list_requests` narrowed (A13). An unknown value is BadInput, never an
    empty list: "no such status" and "none in that status" differ. A request
    queued before `kind` existed is a sign-up, as approval treats it."""
    if status is not None and status not in REQUEST_STATUSES:
        raise BadInput(f"Unknown status {status!r}. Expected one of: {', '.join(REQUEST_STATUSES)}.")
    if kind is not None and kind not in REQUEST_KINDS:
        raise BadInput(f"Unknown kind {kind!r}. Expected one of: {', '.join(REQUEST_KINDS)}.")
    return [r for r in list_requests()
            if (status is None or r["status"] == status)
            and (kind is None or (r["kind"] or "signup") == kind)]


def console_summary() -> dict:
    """A9/A10 tiles: counts only, read in ONE snapshot so a reissue between two
    counts cannot show both tokens active (B7 §7.5). Cheap enough for a badge."""
    with db.snapshot() as conn:
        pending = {r["kind"]: r["n"] for r in conn.execute(
            "SELECT COALESCE(kind, 'signup') AS kind, COUNT(*) AS n FROM requests "
            "WHERE status = 'pending' GROUP BY COALESCE(kind, 'signup')")}
        tokens = _all_tokens(conn)
        accounts = conn.execute("SELECT COUNT(*) AS n FROM profiles").fetchone()["n"]
    counts = {"active": 0, "used_up": 0, "revoked": 0, "expired": 0}
    for row in tokens:
        counts[token_status(row).replace("-", "_")] += 1
    # `limits` (Frontend Round 58 item 4): the console reads the caps instead
    # of hard-coding them. Additive key; the rest of the shape is unchanged.
    return {"limits": {"max_grant_runs": MAX_GRANT_RUNS, "max_runs_balance": MAX_RUNS_BALANCE},
            "requests": {"pending_signup": pending.get("signup", 0),
                         "pending_topup": pending.get("topup", 0)},
            "tokens": counts, "accounts": accounts, "generated_at": _now()}


def _token_out(row: dict) -> dict:
    """The one token row the console shows (B7 §2.4, an allowlist): the
    6-character prefix is the only token-derived value."""
    return {"id": row["id"], "prefix": row["token_prefix"] or "", "identifier": row["identifier"],
            "profile_id": row["profile_id"], "role": row["role"], "status": token_status(row),
            "runs_remaining": row["runs_remaining"], "runs_allowed": row["runs_allowed"],
            "created": row["created"],
            "last_used_at": row["last_used_at"], "expires_at": row["expires_at"],
            "revoked_at": row["revoked_at"], "revoked_by": row["revoked_by"]}


def token_page(status: str | None = None, q: str | None = None, limit=PAGE_DEFAULT,
               cursor: str | None = None) -> dict:
    """A16: `{tokens, total, next_cursor}`, newest first. `q` matches a
    case-folded part of the name, or the start of a token id or display
    prefix; never a hash. Status is derived, so it is filtered here in Python,
    after one read: fine at this scale (hundreds of tokens), not at millions."""
    if status is not None and status not in TOKEN_STATUSES:
        raise BadInput(f"Unknown status {status!r}. Expected one of: {', '.join(TOKEN_STATUSES)}.")
    with db.reading() as conn:
        rows = _all_tokens(conn)
    if status is not None:
        rows = [r for r in rows if token_status(r) == status]
    needle = _folded(q)
    if needle:
        rows = [r for r in rows if needle in _folded(r["identifier"])
                or (r["id"] or "").casefold().startswith(needle)
                or (r["token_prefix"] and r["token_prefix"].casefold().startswith(needle))]
    page, next_cursor = _paged(rows, limit, cursor)
    return {"tokens": [_token_out(r) for r in page], "total": len(rows), "next_cursor": next_cursor}


def account_page(q: str | None = None, limit=PAGE_DEFAULT, cursor: str | None = None) -> dict:
    """A27: `{accounts, total, next_cursor}`, newest first, read in one
    snapshot. One row builder; no `identifier_norm`, no token prefix.
    `live_token_id`/`runs_remaining`/`runs_allowed` follow `token_for_profile` (the newest
    live token, the one a password session spends). `pending_requests`
    counts pending top-ups on the account's tokens (a sign-up has no account
    yet). A legacy token not yet tied to a profile has no account row: it is in
    the token list only."""
    with db.snapshot() as conn:
        accounts = [dict(r) for r in conn.execute(
            "SELECT rowid AS _rowid, profile_id, display, created FROM profiles "
            "ORDER BY created DESC, rowid DESC")]
        tokens = _all_tokens(conn)
        topups = [r["token_id"] for r in conn.execute(
            "SELECT token_id FROM requests WHERE status = 'pending' AND kind = 'topup'")]
        with_password = user_accounts.profiles_with_password(conn)
        needle = _folded(q)
        if needle:
            accounts = [a for a in accounts if needle in _folded(a["display"])
                        or a["profile_id"].casefold().startswith(needle)]
        page, next_cursor = _paged(accounts, limit, cursor)
        out = []
        for a in page:
            mine = _account_tokens(conn, a["profile_id"], tokens)
            live = [t for t in mine if _is_live(t)]
            ids = {t["id"] for t in mine}
            out.append({"profile_id": a["profile_id"], "display": a["display"],
                        "created": a["created"],
                        "live_token_id": live[0]["id"] if live else None,
                        "runs_remaining": live[0]["runs_remaining"] if live else None,
                        "runs_allowed": live[0]["runs_allowed"] if live else None,
                        "tokens_total": len(mine), "tokens_live": len(live),
                        "pending_requests": sum(1 for t in topups if t in ids),
                        "has_password": a["profile_id"] in with_password})
    return {"accounts": out, "total": len(accounts), "next_cursor": next_cursor}


def issue_token(identifier: str | None = None, profile_id: str | None = None, runs: int = 1,
                before_commit=None) -> dict:
    """A11/A12: an admin mints a token directly, no request (B7 §2.3).

    Exactly one of `identifier` (a NEW account: same name rules and the same
    409 as approving a sign-up, never attaching to an existing account by a
    typed name) or `profile_id` (an existing account that has no live token:
    409 if it has one, with the fix named; 404 if there is no such account).
    Account and token are written in one transaction. `before_commit(record)`
    runs inside it, after the row is written: the route's must-succeed audit
    line, so a secret is never minted unaudited (B7 §7.4).

    Returns `{token, token_id, profile_id, identifier, runs_remaining}`; the
    raw `token` is shown here once and stored only as its hash.

    Pending top-ups on the account's dead tokens: the newest moves to the new
    token, any others are rejected.

    A note on an account whose token merely EXPIRED (never revoked): its
    password, if any, was not ended, so the fresh token brings password
    sign-in back with it. A revoke or reissue already ended it.
    """
    if (identifier is None) == (profile_id is None):
        raise BadInput("Give exactly one of identifier or profile_id.")
    _check_runs(runs)
    rejected: list[str] = []
    with db.transaction() as conn:
        if identifier is not None:
            try:
                key = profiles.normalise_identifier(identifier)
                user_accounts.check_new_name(key)
            except (profiles.ProfileError, user_accounts.AccountError) as exc:
                raise BadInput(str(exc)) from exc
            if _name_held_by_a_token(conn, identifier):
                raise AuthError("An account already exists for that name.")
            try:
                pid = profiles.create_profile(identifier)
            except profiles.ProfileError as exc:
                raise AuthError(str(exc)) from exc
            name = " ".join(identifier.split())
        else:
            row = conn.execute("SELECT display FROM profiles WHERE profile_id = ?",
                               (profile_id,)).fetchone()
            if row is None:
                raise NotFound("No such account.")
            mine = _account_tokens(conn, profile_id)
            live = [t for t in mine if _is_live(t)]
            if live:
                raise AuthError(f"This account already has a live token ({live[0]['id']}). "
                                "Grant it runs instead, or reissue it if it was lost.")
            pid = profile_id
            name = mine[0]["identifier"] if mine else (row["display"] or profile_id)
        record = {
            "id": f"t-{uuid.uuid4().hex[:8]}",
            "token": secrets.token_urlsafe(32),
            "identifier": name,
            "profile_id": pid,
            "role": "user",
            "runs_remaining": runs,
            "created": _now(),
            "request_id": None,
        }
        _insert_token(conn, record, runs)
        if profile_id is not None and mine:
            # As reissue_token does: a pending top-up on the account's dead
            # token moves to the new one, or it could never be approved and
            # would hold a MAX_PENDING slot (B7 review). Several dead tokens
            # can each hold one: the newest moves, the rest are rejected, so
            # the new token has at most one, as create_topup_request keeps it.
            dead = [t["id"] for t in mine]
            waiting = [r["id"] for r in conn.execute(
                "SELECT id FROM requests WHERE kind = 'topup' AND status = 'pending' "
                f"AND token_id IN ({', '.join('?' * len(dead))}) ORDER BY created DESC, rowid DESC",
                tuple(dead))]
            if waiting:
                conn.execute("UPDATE requests SET token_id = ? WHERE id = ?", (record["id"], waiting[0]))
                for extra in waiting[1:]:
                    _resolve(conn, extra, "rejected")
                    rejected.append(extra)
        if before_commit is not None:
            before_commit(record)
    # `rejected_requests` is for the route's audit lines only; it pops it.
    return {"token": record["token"], "token_id": record["id"], "profile_id": pid,
            "identifier": name, "runs_remaining": runs, "rejected_requests": rejected}


def grant_runs(profile_id: str, runs: int) -> dict:
    """A18: add runs to an account's ONE live token, in one transaction (B7
    §7.6). 404 no such account; 409 when it has no live token (runs granted to
    a dead one could never be spent) or more than one (the fix is named); 409
    past MAX_RUNS_BALANCE. The ceiling is in the UPDATE's own WHERE clause,
    so two grants at once cannot both slip under it."""
    _check_runs(runs)
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM profiles WHERE profile_id = ?", (profile_id,)).fetchone() is None:
            raise NotFound("No such account.")
        live = [t for t in _account_tokens(conn, profile_id) if _is_live(t)]
        if not live:
            raise AuthError("This account has no live token, so the runs could not be spent. "
                            "Issue it a token first.")
        if len(live) > 1:
            raise AuthError("This account has more than one live token ("
                            + ", ".join(t["id"] for t in live)
                            + "). Revoke the ones not in use, then grant.")
        token_id = live[0]["id"]
        cur = conn.execute("UPDATE tokens SET runs_remaining = COALESCE(runs_remaining, 0) + ?, "
                           "runs_allowed = runs_allowed + ? "   # NULL stays NULL: unknown
                           "WHERE id = ? AND revoked_at IS NULL "
                           "AND COALESCE(runs_remaining, 0) + ? <= ?",
                           (runs, runs, token_id, runs, MAX_RUNS_BALANCE))
        if cur.rowcount != 1:
            raise AuthError(f"That would take this account past {MAX_RUNS_BALANCE} runs.")
        left = conn.execute("SELECT runs_remaining FROM tokens WHERE id = ?",
                            (token_id,)).fetchone()["runs_remaining"]
    return {"ok": True, "profile_id": profile_id, "token_id": token_id, "runs_remaining": left}
