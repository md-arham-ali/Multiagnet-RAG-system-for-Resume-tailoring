"""
User passwords, user sessions and saved UI state - batch B5 of
`backend/user_admin_batches.md` (U1, U4, U10, U12, S10 user side). Pure store
code: no FastAPI import, and **no import of `store`** (store imports this
module; spec §13.1). It owns only its own four tables and takes everything
else (a profile id, a request id, a verified hash) as an argument.

`accounts.db` tables (schema 4, `backend/auth/db.py`):

    user_credentials   profile_id PK -> profiles, pw_hash, created, last_login, password_changed
    user_sessions      sid_hash PK, profile_id -> profiles, created, expires_at, user_agent
    request_passwords  request_id PK -> requests, pw_hash    (a sign-up waiting for approval)
    user_state         profile_id PK -> profiles, state, updated

**A password signs in to an account; the account's credit still lives on its
token row** (DEC-209 default, spec §2). So a session is only as alive as the
account's newest live token: `store.check_token` refuses a session whose
account has none, with the same 401 as any dead credential. And a password
dies with its credit row (spec §13.12, T10): `store.revoke_token` and
`store.reissue_token` call `end_password_access` in their own transaction, so
a password or session set up with a leaked token does not survive the
admin's revoke or reissue. The holder of the new token sets a new password.

**Sessions mirror `admins.py`:** a random id shown once, only its SHA-256
stored, fixed lifetime, lazy expiry, every session of the account ended in the
same transaction as a password change (A8 pattern). The id carries a `us_`
prefix so `check_token` asks this table only for values that can be sessions;
a token that happens to start with `us_` and matches no session simply falls
through to the token lookup.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from backend.auth import crypto, db

log = logging.getLogger("backend")

SESSION_PREFIX = "us_"
# Its own constant (spec §3, [OPEN]): the same 12 h as an admin session until
# the owner decides; U2's 7-day login stays parked.
USER_SESSION_TTL_HOURS = 12
MAX_USER_AGENT = 200
# U12: 4 KB of saved UI state per account, measured in UTF-8 bytes of the
# stored JSON text, not characters (spec §4).
MAX_STATE_BYTES = 4096

# S4 / DEC-204, applied when an account is CREATED (sign-up) only, never when
# resolving or signing in [OPEN: the owner may widen it to Unicode letters].
# Checked on the normalised name, so the rule is about what the account key
# can contain: ASCII letters and digits, space, dot, underscore, hyphen.
NAME_CHARSET = "letters a-z, digits, space, . _ -"
_NAME_RE = re.compile(r"[a-z0-9 ._-]+")


class AccountError(Exception):
    """A refused account operation. The message is safe to show the caller."""


class AlreadySet(AccountError):
    """set_first_password on an account that already has a password (409)."""


class CredentialGone(AccountError):
    """The token that asked for a first password was revoked or replaced while
    the KDF ran. The route answers 401: that credential is dead."""


class WrongPassword(AccountError):
    """The current password given to change_password is not the stored one.
    Its own type so the route can count guesses (as admins.WrongPassword)."""


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _now() -> str:
    return _now_dt().isoformat()


def check_new_name(identifier_norm: str) -> None:
    """Raise AccountError if a NEW account may not take this normalised name.
    Reveals nothing about other accounts: it looks only at the string."""
    if not _NAME_RE.fullmatch(identifier_norm or ""):
        raise AccountError(f"A name may only use {NAME_CHARSET}.")


def policy() -> dict:
    """What the sign-up form needs before anyone is signed in (DEC-203)."""
    return {"password_min": crypto.PASSWORD_MIN, "password_max": crypto.PASSWORD_MAX,
            "name_max": 64, "name_charset": NAME_CHARSET}


# --- accounts being deleted (backend/account_delete.py, DEC-402) ---------------
# In memory: one process serves the API. An id stays here after a delete that
# succeeded, so a request that signed in before it cannot write afterwards.
CLOSING = "This account is being deleted."
_closing: set[str] = set()
_closing_lock = threading.Lock()


def begin_closing(profile_id: str) -> bool:
    """Mark the account. False if it already was."""
    with _closing_lock:
        if profile_id in _closing:
            return False
        _closing.add(profile_id)
        return True


def end_closing(profile_id: str) -> None:
    with _closing_lock:
        _closing.discard(profile_id)


def is_closing(profile_id: str | None) -> bool:
    with _closing_lock:
        return profile_id in _closing


# --- passwords waiting on a sign-up request ------------------------------------
def stash_request_password(conn: sqlite3.Connection, request_id: str, pw_hash: str) -> None:
    """Keep a sign-up's password hash until the request is decided. Caller holds
    the transaction that inserts the request."""
    conn.execute("INSERT INTO request_passwords (request_id, pw_hash) VALUES (?, ?)",
                 (request_id, pw_hash))


def take_request_password(conn: sqlite3.Connection, request_id: str) -> str | None:
    """The waiting hash for this request, removed. None for a token-only request."""
    row = conn.execute("SELECT pw_hash FROM request_passwords WHERE request_id = ?",
                       (request_id,)).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM request_passwords WHERE request_id = ?", (request_id,))
    return row["pw_hash"]


def drop_request_password(conn: sqlite3.Connection, request_id: str) -> None:
    """Forget a waiting hash (the request was rejected). Requests are never
    deleted, so the ON DELETE CASCADE alone would never fire (spec §13.3)."""
    conn.execute("DELETE FROM request_passwords WHERE request_id = ?", (request_id,))


def request_ids_with_password(conn: sqlite3.Connection) -> set[str]:
    return {r["request_id"] for r in conn.execute("SELECT request_id FROM request_passwords")}


def credential_exists(conn: sqlite3.Connection, profile_id: str | None) -> bool:
    """Whether this account has a password, on the caller's connection: read
    just before `end_password_access`, so a revoke or reissue reply can say a
    password was ended (B7 review)."""
    if not profile_id:
        return False
    return conn.execute("SELECT 1 FROM user_credentials WHERE profile_id = ?",
                        (profile_id,)).fetchone() is not None


def profiles_with_password(conn: sqlite3.Connection) -> set[str]:
    """Accounts that have a password, read on the caller's connection (the
    console's account list reads it inside one snapshot, B7). Ids only."""
    return {r["profile_id"] for r in conn.execute("SELECT profile_id FROM user_credentials")}


# --- credentials ---------------------------------------------------------------
def end_password_access(conn: sqlite3.Connection, profile_id: str | None) -> int:
    """Delete an account's password and every one of its sessions, inside the
    caller's transaction (a token revoke or reissue). Returns sessions ended."""
    if not profile_id:
        return 0
    conn.execute("DELETE FROM user_credentials WHERE profile_id = ?", (profile_id,))
    return conn.execute("DELETE FROM user_sessions WHERE profile_id = ?", (profile_id,)).rowcount


def install_credential(conn: sqlite3.Connection, profile_id: str, pw_hash: str) -> None:
    """Give a brand-new account the password its sign-up carried (approval).
    Inside the approval's transaction; the profile row was just created."""
    conn.execute("INSERT INTO user_credentials (profile_id, pw_hash, created) VALUES (?, ?, ?)",
                 (profile_id, pw_hash, _now()))


def password_hash(profile_id: str | None) -> str | None:
    """The stored hash for an account, or None if it has no password."""
    if not profile_id:
        return None
    with db.reading() as conn:
        row = conn.execute("SELECT pw_hash FROM user_credentials WHERE profile_id = ?",
                           (profile_id,)).fetchone()
    return row["pw_hash"] if row else None


def has_password(profile_id: str | None) -> bool:
    return password_hash(profile_id) is not None


def set_first_password(profile_id: str, new: str, token_id: str) -> None:
    """A password for an account that has none (a token holder, spec §13.12).
    AccountError if it already has one: changing it needs the current
    password, signed in with a session. One guarded INSERT, so two concurrent
    first-sets cannot both win. The cheap check runs first, so a 409 costs no
    KDF (B5 review: a loop of first-sets was an unbounded CPU path)."""
    if has_password(profile_id):
        raise AlreadySet("This account already has a password. Sign in with it to change it.")
    try:
        pw_hash = crypto.hash_password(new)
    except crypto.PasswordError as exc:
        raise AccountError(str(exc)) from exc
    with db.transaction() as conn:
        # The one read of `tokens` in this module (it owns no token logic):
        # the insert is tied to the token that asked still being live, in the
        # same transaction. Otherwise a revoke or reissue committed during the
        # KDF above would end password access first (DEC-269) and this insert
        # would then leave the leaker's password on the account (fix check
        # 2026-11-25). Expiry is compared as ISO text, the form every writer uses.
        alive = conn.execute("SELECT 1 FROM tokens WHERE id = ? AND profile_id = ? "
                             "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)",
                             (token_id, profile_id, _now())).fetchone()
        if alive is None:
            raise CredentialGone("This token is no longer valid.")
        cur = conn.execute("INSERT INTO user_credentials (profile_id, pw_hash, created, password_changed) "
                           "SELECT ?, ?, ?, ? WHERE NOT EXISTS "
                           "(SELECT 1 FROM user_credentials WHERE profile_id = ?)",
                           (profile_id, pw_hash, _now(), _now(), profile_id))
        if cur.rowcount != 1:
            raise AlreadySet("This account already has a password. Sign in with it to change it.")


def change_password(profile_id: str, current: str, new: str) -> int:
    """Set a new password after checking the current one, and end EVERY session
    of this account in the same transaction. Returns how many were ended.
    WrongPassword for a wrong current one; AccountError for a new one outside
    the policy or equal to the current."""
    stored = password_hash(profile_id)
    if not crypto.check_password(current, stored):
        raise WrongPassword("The current password is not correct.")
    if new == current:
        raise AccountError("The new password must be different from the current one.")
    return set_password(profile_id, new, expected_hash=stored)


def set_password(profile_id: str, new: str, expected_hash: str | None = None) -> int:
    """Set (or reset) an account's password and end all its sessions. Returns
    how many sessions were ended. Without `expected_hash` it is the CLI's reset
    (shell access is the credential) and creates the row if there is none.
    With it, the write happens only if the stored hash is still that one: a
    reset committed during the ~0.3 s KDF of change_password must not be
    silently overwritten by a check of the old password (DEC-217's rule)."""
    try:
        pw_hash = crypto.hash_password(new)
    except crypto.PasswordError as exc:
        raise AccountError(str(exc)) from exc
    with db.transaction() as conn:
        if expected_hash is None:
            conn.execute("INSERT INTO user_credentials (profile_id, pw_hash, created, password_changed) "
                         "VALUES (?, ?, ?, ?) ON CONFLICT(profile_id) DO UPDATE SET "
                         "pw_hash = excluded.pw_hash, password_changed = excluded.password_changed",
                         (profile_id, pw_hash, _now(), _now()))
        else:
            cur = conn.execute("UPDATE user_credentials SET pw_hash = ?, password_changed = ? "
                               "WHERE profile_id = ? AND pw_hash = ?",
                               (pw_hash, _now(), profile_id, expected_hash))
            if cur.rowcount != 1:
                raise AccountError("The password was changed meanwhile. Sign in again.")
        return conn.execute("DELETE FROM user_sessions WHERE profile_id = ?", (profile_id,)).rowcount


# --- sessions ------------------------------------------------------------------
def create_session(profile_id: str, verified_hash: str, user_agent: str | None = None) -> dict | None:
    """A new session for an account whose password was just verified against
    `verified_hash`, else None. Inserted only if that hash is STILL the stored
    one (the KDF ran outside any lock; a reset meanwhile ends every session and
    must not be followed by a fresh one for the old password - admins.login's
    guard). Returns `{"session": <raw id, shown once>, "expires_at"}`."""
    raw = SESSION_PREFIX + secrets.token_urlsafe(32)
    expires = _now_dt() + timedelta(hours=USER_SESSION_TTL_HOURS)
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO user_sessions (sid_hash, profile_id, created, expires_at, user_agent) "
            "SELECT ?, ?, ?, ?, ? WHERE EXISTS "
            "(SELECT 1 FROM user_credentials WHERE profile_id = ? AND pw_hash = ?)",
            (crypto.hash_secret(raw), profile_id, _now(), expires.isoformat(),
             (user_agent or "")[:MAX_USER_AGENT], profile_id, verified_hash))
        if cur.rowcount != 1:
            return None
        conn.execute("UPDATE user_credentials SET last_login = ? WHERE profile_id = ?",
                     (_now(), profile_id))
    return {"session": raw, "expires_at": expires.isoformat()}


def is_session_value(raw: str | None) -> bool:
    return bool(raw) and raw.startswith(SESSION_PREFIX)


def resolve_session(raw: str | None) -> tuple[dict | None, str | None]:
    """`(session, reason)` for a presented bearer value.

    `session` is `{"profile_id", "expires_at"}` for a live user session;
    otherwise None with reason "unknown" or "expired". An expired row is
    deleted on the way; an unreadable `expires_at` refuses as expired, never a
    500. Only values with the session prefix are looked up (one indexed read).
    """
    if not is_session_value(raw):
        return None, "unknown"
    sid_hash = crypto.hash_secret(raw)
    with db.reading() as conn:
        row = conn.execute("SELECT sid_hash, profile_id, expires_at FROM user_sessions "
                           "WHERE sid_hash = ?", (sid_hash,)).fetchone()
    if row is None or not secrets.compare_digest(row["sid_hash"], sid_hash):
        return None, "unknown"
    try:
        until = datetime.fromisoformat(row["expires_at"])
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        until = None
    if until is None or _now_dt() >= until:
        try:
            with db.transaction() as conn:
                conn.execute("DELETE FROM user_sessions WHERE sid_hash = ?", (sid_hash,))
        except sqlite3.Error as exc:
            log.warning("could not delete an expired user session: %s", exc)
        return None, "expired"
    return {"profile_id": row["profile_id"], "expires_at": row["expires_at"]}, None


def logout(raw: str | None) -> bool:
    """End the presented session. True if one was deleted. Never raises for an
    unknown or stale value, so a stale browser copy can always be cleared."""
    return logout_named(raw) is not None


def logout_named(raw: str | None) -> str | None:
    """As `logout`, returning the profile_id of the session deleted, or None.
    Read and delete in one transaction (B8), expired or not, so the audit line
    names the account whose row this call really removed."""
    if not is_session_value(raw):
        return None
    sid = crypto.hash_secret(raw)
    with db.transaction() as conn:
        row = conn.execute("SELECT profile_id FROM user_sessions WHERE sid_hash = ?", (sid,)).fetchone()
        if row is None:
            return None
        cur = conn.execute("DELETE FROM user_sessions WHERE sid_hash = ?", (sid,))
        return row["profile_id"] if cur.rowcount == 1 else None


def end_all_sessions(profile_id: str) -> int:
    """End every session of one account (CLI). Returns the count."""
    with db.transaction() as conn:
        return conn.execute("DELETE FROM user_sessions WHERE profile_id = ?", (profile_id,)).rowcount


# --- saved UI state (U12) ------------------------------------------------------
def get_state(profile_id: str) -> dict:
    """`{"state": {...}, "updated": <iso> | None}`; an empty state if none saved.
    A row that will not parse reads as empty (logged), never a 500."""
    with db.reading() as conn:
        row = conn.execute("SELECT state, updated FROM user_state WHERE profile_id = ?",
                           (profile_id,)).fetchone()
    if row is None:
        return {"state": {}, "updated": None}
    try:
        state = json.loads(row["state"])
    except (TypeError, ValueError):
        log.warning("user_state for %s does not parse; answering empty", profile_id)
        state = {}
    return {"state": state if isinstance(state, dict) else {}, "updated": row["updated"]}


def put_state(profile_id: str, state: dict) -> dict:
    """Replace the account's saved state. AccountError over MAX_STATE_BYTES.
    Returns `{"updated", "bytes"}`.

    Size = UTF-8 bytes of COMPACT JSON (no spaces, non-ASCII kept as is),
    which is what the browser's `JSON.stringify` sends and what is stored.
    Not the spec's `json.dumps(...)` default form; the owed test must build its
    4,097-byte case this way. NaN/Infinity and lone surrogates are refused: the
    first would make every later GET a 500 (the response encoder refuses
    them), the second the write itself."""
    if not isinstance(state, dict):
        raise AccountError("State must be a JSON object.")
    try:
        text = json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        size = len(text.encode("utf-8"))
    except ValueError as exc:   # UnicodeEncodeError is a ValueError
        raise AccountError("State must be plain JSON (no NaN, Infinity or broken text).") from exc
    if size > MAX_STATE_BYTES:
        raise AccountError(f"Saved state must be {MAX_STATE_BYTES} bytes or fewer (this is {size}).")
    updated = _now()
    with db.transaction() as conn:
        conn.execute("INSERT INTO user_state (profile_id, state, updated) VALUES (?, ?, ?) "
                     "ON CONFLICT(profile_id) DO UPDATE SET state = excluded.state, "
                     "updated = excluded.updated", (profile_id, text, updated))
    return {"updated": updated, "bytes": size}
