"""
Admin accounts and admin sessions — batch B4 of `backend/user_admin_batches.md`
(A1, A5, A6, A7, A8, S10 admin side). Pure store code: no FastAPI import.

`accounts.db` tables (schema 3, `backend/auth/db.py`):

    admins          username PK, display, pw_hash, created, last_login, password_changed
    admin_sessions  sid_hash PK, username -> admins (CASCADE), created, expires_at, user_agent

**An admin is a different population, not a user with a flag.** Separate
tables from `profiles`/`tokens`, so a user credential can never resolve to an
admin and the reverse (S10). Every admin acts as the one admin account the
rest of the backend already knows: `store.ADMIN_TOKEN_ID` / `ADMIN_PROFILE_ID`
(unlimited runs, admin-only routes). The admin's own username is carried for
audit and display only.

**Session transport: a bearer, for now.** Signing in returns a random session
id that the browser sends as `Authorization: Bearer <id>`, exactly like an
access token, so the frontend's request layer, the 401 handling and the run
stream's `?token=` all work unchanged. Whether sessions move to an HttpOnly
cookie is batch B6's call (B0 tension 2); this table already holds what a
cookie session would need. Only the SHA-256 of the session id is stored
(`crypto.hash_secret`), the same rule as tokens.

**`ADMIN_TOKEN` stays** as the break-glass way in (B0 tension 6 is unanswered;
keeping it changes nothing for the running deploy). It is still compared first,
before the database is opened (DEC-102).

**First admin:** only `python -m backend.admin_cli init`. There is no web form
for it, so nobody can race an empty install for the admin seat.
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone

from backend.auth import crypto, db

log = logging.getLogger("backend")

# Its own constant, not shared with any user session lifetime: the privileged
# surface gets the shorter window (reference design §1.1).
ADMIN_SESSION_TTL_HOURS = 12
MAX_USERNAME = 64
MAX_USER_AGENT = 200


class AdminError(Exception):
    """A refused admin operation. The message is safe to show the caller."""


class WrongPassword(AdminError):
    """The current password given to change_password is not the stored one.
    Its own type so the route can count guesses (DEC-222)."""


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _now() -> str:
    return _now_dt().isoformat()


def normalise_username(username: str) -> str:
    """The admin uniqueness key: NFKC, trimmed, case-folded, inner whitespace
    collapsed. Not `profiles.normalise_identifier`: that one reserves "admin",
    which is exactly the name an admin is likely to pick, and admins live in
    their own table, so a user name and an admin name can never collide."""
    text = unicodedata.normalize("NFKC", username or "").strip().casefold()
    text = " ".join(text.split())
    if not text:
        raise AdminError("A username is required.")
    if len(text) > MAX_USERNAME:
        raise AdminError(f"Username must be {MAX_USERNAME} characters or fewer.")
    if ":" in text:
        raise AdminError("Username may not contain ':'.")
    return text


def count() -> int:
    with db.reading() as conn:
        return conn.execute("SELECT COUNT(*) FROM admins").fetchone()[0]


def list_admins() -> list[dict]:
    """Every admin, no password material (the one place rows leave this module)."""
    with db.reading() as conn:
        rows = conn.execute("SELECT username, display, created, last_login, password_changed "
                            "FROM admins ORDER BY created, username")
        return [dict(r) for r in rows]


def create_admin(username: str, password: str) -> dict:
    """A new admin. Raises AdminError on a taken name or a password outside the
    policy (crypto.PasswordError is re-raised as AdminError, same message)."""
    key = normalise_username(username)
    if "@" in key:
        # `admin:@token` names the break-glass ADMIN_TOKEN in the audit log (B7
        # review): an admin called "@token" would be indistinguishable. Refused
        # at creation only, so an existing name still signs in.
        raise AdminError("An admin username may not contain '@'.")
    try:
        pw_hash = crypto.hash_password(password)
    except crypto.PasswordError as exc:
        raise AdminError(str(exc)) from exc
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM admins WHERE username = ?", (key,)).fetchone():
            raise AdminError("An admin with that username already exists.")
        conn.execute("INSERT INTO admins (username, display, pw_hash, created) VALUES (?, ?, ?, ?)",
                     (key, (username or "").strip(), pw_hash, _now()))
    return {"username": key, "display": (username or "").strip()}


def login(username: str, password: str, user_agent: str | None = None) -> dict | None:
    """A new session for a correct username + password, else None.

    One generic None for every failure (unknown name, wrong password, a name
    that does not even normalise): the route answers all of them with the same
    401, and `crypto.check_password` costs one full KDF whether or not the name
    exists (S3), so neither the answer nor its timing says which part was wrong.

    Returns `{"session": <raw id, shown once>, "username", "expires_at"}`. The
    raw id is never stored.
    """
    try:
        key = normalise_username(username)
    except AdminError:
        key = None
    stored = None
    if key is not None:
        with db.reading() as conn:
            row = conn.execute("SELECT pw_hash FROM admins WHERE username = ?", (key,)).fetchone()
        stored = row["pw_hash"] if row else None
    if not crypto.check_password(password, stored) or key is None:
        return None
    raw = secrets.token_urlsafe(32)
    expires = _now_dt() + timedelta(hours=ADMIN_SESSION_TTL_HOURS)
    with db.transaction() as conn:
        # Insert only if the password checked above is STILL the admin's. The
        # check runs a ~0.3 s KDF outside any lock; a password reset committed
        # in that window (which ends every session, A8) must not be followed
        # by a fresh session for the old password (review 2026-11-19, DEC-217).
        cur = conn.execute(
            "INSERT INTO admin_sessions (sid_hash, username, created, expires_at, user_agent) "
            "SELECT ?, ?, ?, ?, ? WHERE EXISTS "
            "(SELECT 1 FROM admins WHERE username = ? AND pw_hash = ?)",
            (crypto.hash_secret(raw), key, _now(), expires.isoformat(),
             (user_agent or "")[:MAX_USER_AGENT], key, stored))
        if cur.rowcount != 1:
            return None
        conn.execute("UPDATE admins SET last_login = ? WHERE username = ?", (_now(), key))
    return {"session": raw, "username": key, "expires_at": expires.isoformat()}


def resolve_session(raw: str | None) -> tuple[dict | None, str | None]:
    """`(session, reason)` for a presented bearer value.

    `session` is `{"username", "display", "expires_at"}` for a live admin
    session; otherwise None with reason "unknown" or "expired". An expired row
    is deleted on the way (lazy expiry: nothing has to sweep the table). An
    unreadable `expires_at` refuses as expired, never a 500.

    Called by `store.check_token` for every bearer that is not ADMIN_TOKEN, so
    it must stay one indexed lookup.
    """
    if not raw:
        return None, "unknown"
    sid_hash = crypto.hash_secret(raw)
    with db.reading() as conn:
        row = conn.execute(
            "SELECT s.sid_hash, s.username, s.expires_at, a.display FROM admin_sessions s "
            "JOIN admins a ON a.username = s.username WHERE s.sid_hash = ?", (sid_hash,)).fetchone()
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
                conn.execute("DELETE FROM admin_sessions WHERE sid_hash = ?", (sid_hash,))
        except sqlite3.Error as exc:
            log.warning("could not delete an expired admin session: %s", exc)
        return None, "expired"
    return {"username": row["username"], "display": row["display"],
            "expires_at": row["expires_at"]}, None


def logout(raw: str | None) -> bool:
    """End the presented session. True if one was deleted. Never raises for an
    unknown or stale id, so a stale browser copy can always be cleared."""
    return logout_named(raw) is not None


def logout_named(raw: str | None) -> str | None:
    """As `logout`, returning the username of the session deleted, or None.
    Read and delete in one transaction (B8): the audit line names the admin
    whose row this call really removed, expired or not, with no window for
    another request to end it in between."""
    if not raw:
        return None
    sid = crypto.hash_secret(raw)
    with db.transaction() as conn:
        row = conn.execute("SELECT username FROM admin_sessions WHERE sid_hash = ?", (sid,)).fetchone()
        if row is None:
            return None
        cur = conn.execute("DELETE FROM admin_sessions WHERE sid_hash = ?", (sid,))
        return row["username"] if cur.rowcount == 1 else None


def change_password(username: str, current: str, new: str) -> int:
    """Set a new password after checking the current one (A7), and end EVERY
    session of this admin in the same transaction (A8), so a stolen session
    dies with the old password. Returns how many sessions were ended.

    Raises AdminError for a wrong current password (generic text), a new one
    outside the policy, or a new one equal to the current.
    """
    key = normalise_username(username)
    with db.reading() as conn:
        row = conn.execute("SELECT pw_hash FROM admins WHERE username = ?", (key,)).fetchone()
    if not crypto.check_password(current, row["pw_hash"] if row else None):
        raise WrongPassword("The current password is not correct.")
    if new == current:
        raise AdminError("The new password must be different from the current one.")
    # Guarded on the hash just verified, for the same reason as login: a reset
    # in between must not be silently overwritten by a check of the old one.
    return set_password(key, new, expected_hash=row["pw_hash"])


def set_password(username: str, new: str, expected_hash: str | None = None) -> int:
    """Set a password without the current one (the CLI's reset, run by someone
    with shell access to the server). Ends every session of this admin.
    Returns how many sessions were ended.

    `expected_hash`, when given, makes the update conditional on the stored
    hash still being that one (change_password's verified hash); if it changed
    meanwhile, AdminError and nothing is written."""
    key = normalise_username(username)
    try:
        pw_hash = crypto.hash_password(new)
    except crypto.PasswordError as exc:
        raise AdminError(str(exc)) from exc
    with db.transaction() as conn:
        cur = conn.execute("UPDATE admins SET pw_hash = ?, password_changed = ? WHERE username = ? "
                           "AND (? IS NULL OR pw_hash = ?)",
                           (pw_hash, _now(), key, expected_hash, expected_hash))
        if cur.rowcount != 1:
            if expected_hash is not None:
                raise AdminError("The password was changed meanwhile. Sign in again.")
            raise AdminError("No admin with that username.")
        ended = conn.execute("DELETE FROM admin_sessions WHERE username = ?", (key,)).rowcount
    return ended


def end_all_sessions(username: str | None = None) -> int:
    """End every admin session (or one admin's). For the CLI. Returns the count."""
    with db.transaction() as conn:
        if username is None:
            return conn.execute("DELETE FROM admin_sessions").rowcount
        return conn.execute("DELETE FROM admin_sessions WHERE username = ?",
                            (normalise_username(username),)).rowcount
