"""
Admin sign-in: `/api/admin/login`, `/logout`, `/me`, `/password` — batch B4
(A1, A5, A6, A7, A8). Store logic lives in `backend/auth/admins.py`; this file
is the HTTP edge only.

Status codes follow `backend/deps.py`'s rule: 401 = this credential is no good
(sign in again), 403 = good credential, not allowed this. A failed admin login
is a 401 with one fixed sentence whatever was wrong; the frontend must exempt
this route from its global "401 = sign out" handler the same way it exempts
`/auth/login` (asked in `frontend/bugs.md`).

No CSRF guard: every credential here travels in the `Authorization` header,
which a cross-site page cannot set. Batch B6 adds one if sessions move to a
cookie.
"""

from __future__ import annotations

import logging
import secrets
import threading
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import config
from backend import logplane
from backend.auth import admins, crypto, store, throttle
from backend.deps import AdminIdentity, client_host, is_break_glass

log = logging.getLogger("backend")

router = APIRouter(prefix="/admin")

# Same sentence as `/user/login` since B5 (spec §13.15: both doors share it).
LOGIN_FAILED = "Wrong name or password."
TOO_MANY = "Too many attempts. Try again later."
# Same body as every other dead credential (deps.py, DEC-205).
UNAUTHENTICATED = "Invalid or missing access token"

# /admin/password answers "current password is not correct" to whoever holds a
# session, so a stolen 12-hour session could guess the real password without
# limit, outside the login door (review 2026-11-22). After this many wrong
# guesses on one session, that session is ended. In memory, per process: one
# uvicorn worker, and a restart only gives a stolen session back 3 more guesses
# (DEC-222). Bounded so the dict cannot grow without end.
MAX_WRONG_CURRENT = 3
_wrong_current: dict[str, int] = {}
_wrong_lock = threading.Lock()
_MAX_TRACKED = 4096

# No `max_length` on a password field (B5 review): FastAPI's 422 echoes the
# offending input, so an over-long password came back in the response body.
# The limits are enforced in code: `crypto.verify_password` refuses an
# over-long password as wrong, `hash_password` names the limit in a sentence.
class AdminLogin(BaseModel):
    username: str = Field(min_length=1, max_length=admins.MAX_USERNAME)
    password: str


class PasswordChange(BaseModel):
    current: str
    new: str


def _bearer(authorization: str | None) -> str | None:
    scheme, _, raw = (authorization or "").partition(" ")
    return raw.strip() if scheme.lower() == "bearer" and raw.strip() else None


def _is_admin_token(raw: str | None) -> bool:
    """The break-glass token, compared exactly as store.check_token does, and
    WITHOUT opening the database: it must keep working when accounts.db is
    damaged (DEC-102/DEC-213). The old code resolved a session first, so
    /admin/me answered 500 for break-glass exactly when it was needed.
    One comparison for every route since B8: `deps.is_break_glass`."""
    return is_break_glass(raw)


def _end_locked_session(raw: str, username: str) -> None:
    """End a session that hit MAX_WRONG_CURRENT. The counter is cleared only
    after the session row is really gone: if the delete fails (a locked
    database), the count stays at the limit, so the next attempt is refused
    before any KDF runs instead of getting three fresh guesses."""
    try:
        ended = admins.logout(raw)
    except Exception as exc:
        log.warning("could not end a locked admin session: %s", exc)
        return
    with _wrong_lock:
        _wrong_current.pop(crypto.hash_secret(raw), None)
    # One line per session ended (B8): a concurrent request that already
    # ended it wrote the line; this one deleted nothing.
    if ended:
        logplane.write("audit", event="admin_session_locked", actor=f"admin:{username}")


def _session_or_401(raw: str | None) -> dict:
    """The live session behind this bearer. `require_admin` already resolved
    it once; if it ended in between (a password change in another tab, expiry,
    logout-all), that is a dead credential: 401 like any other, not the 403
    "admin token has no password" the old second lookup fell into."""
    session, _ = admins.resolve_session(raw)
    if session is None:
        raise HTTPException(401, UNAUTHENTICATED)
    return session


def _too_many(retry_after: int) -> JSONResponse:
    """The throttle's refusal: 429, never 401 (the client signs out on 401)."""
    return JSONResponse(status_code=429, content={"detail": TOO_MANY, "retry_after": retry_after},
                        headers={"Retry-After": str(retry_after)})


_client_host = client_host   # S15: one rule for every throttled door (deps.py)


@router.post("/login")
def admin_login(body: AdminLogin, request: Request, response: Response = None):
    """A1. Returns `{session, username, expires_at, identity}`; `session` is
    shown once and sent back as `Authorization: Bearer <session>`; `identity`
    is the `/auth/me` shape (B5, spec §13.15: both login doors answer alike).

    Throttled before the KDF (`auth/throttle.py`, DEC-231): a refusal is a 429
    with `retry_after` in the body and the `Retry-After` header. Never 401 (the
    client signs out on 401) and never 403. The same 429 whether or not the
    name exists. `Cache-Control: no-store` (B7 §7.8): the reply carries a session."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    decision = throttle.ADMIN_LOGIN.begin(body.username, _client_host(request))
    if not decision.allowed:
        if decision.audit:
            logplane.write("audit", event="throttled", actor="anonymous", fields=decision.audit)
        return _too_many(decision.retry_after)
    result = admins.login(body.username, body.password, request.headers.get("user-agent"))
    if result is None:
        # No username in the audit line: a mistyped password is often the
        # password typed into the username box. The throttle's reservation
        # stays: it already counts this failure.
        logplane.write("audit", event="admin_login_failed", actor="anonymous")
        raise HTTPException(401, LOGIN_FAILED)
    throttle.ADMIN_LOGIN.succeeded(decision.ticket)
    logplane.write("audit", event="admin_login_ok", actor=f"admin:{result['username']}")
    # `identity` added in B5 (spec §13.15): both login doors answer
    # {session, expires_at, identity}; `username` stays (additive).
    return {**result, "identity": store.identity_of(
        {**store._admin_identity(), "identifier": result["username"]})}


@router.post("/logout")
def admin_logout(authorization: Annotated[str | None, Header()] = None):
    """A6. Needs no valid session: it ends whatever session id it is given, and
    answers the same either way, so a stale copy can always be cleared."""
    # B8 (S13): the admin is named from the row this call deleted (one
    # transaction), so an expired session's logout is still one line.
    username = admins.logout_named(_bearer(authorization))
    if username is not None:
        logplane.write("audit", event="admin_logout", actor=f"admin:{username}")
    return {"ok": True}


@router.get("/me")
def admin_me(identity: AdminIdentity, authorization: Annotated[str | None, Header()] = None):
    """A5. Who is signed in as admin, and how. `via` is `"session"` for a
    password sign-in, `"admin_token"` for the server's break-glass token (which
    has no expiry and no password)."""
    raw = _bearer(authorization)
    if _is_admin_token(raw):
        return {"username": identity["identifier"], "display": identity["identifier"],
                "via": "admin_token", "expires_at": None}
    session = _session_or_401(raw)
    return {"username": session["username"], "display": session["display"],
            "via": "session", "expires_at": session["expires_at"]}


@router.post("/password")
def admin_password(body: PasswordChange, identity: AdminIdentity, request: Request,
                   authorization: Annotated[str | None, Header()] = None):
    """A7 + A8. Changes the signed-in admin's own password and ends every one
    of their sessions, this one included: the client must sign in again
    (`reauth_required`). Refused (403) for the break-glass token, which belongs
    to no admin account and has no password.

    A wrong `current` also counts against the admin login's per-name throttle
    (B5 §13.9, DEC-262): otherwise a stolen session is a password oracle that
    skips the login door's delay. A throttled try is 429 before any KDF."""
    raw = _bearer(authorization)
    if _is_admin_token(raw):
        raise HTTPException(403, "The server's admin token has no password. "
                                 "Sign in with an admin username to change one.")
    session = _session_or_401(raw)
    key = crypto.hash_secret(raw)
    decision = throttle.ADMIN_LOGIN.begin(session["username"], _client_host(request))
    if not decision.allowed:
        if decision.audit:
            logplane.write("audit", event="throttled", actor=f"admin:{session['username']}",
                           fields={**decision.audit, "route": "admin_password"})
        return _too_many(decision.retry_after)
    # Reserve the attempt BEFORE the ~0.3 s KDF (review of the fixes,
    # 2026-11-22): counting only after it let N parallel guesses all pass the
    # check before the first failure was recorded. A session already at the
    # limit is ended without running the KDF at all.
    with _wrong_lock:
        if len(_wrong_current) >= _MAX_TRACKED:
            _wrong_current.clear()
        locked = _wrong_current.get(key, 0) >= MAX_WRONG_CURRENT
        if not locked:
            _wrong_current[key] = _wrong_current.get(key, 0) + 1
    if locked:
        # No guess is made: hand the throttle's reservation back.
        throttle.ADMIN_LOGIN.release(decision.ticket)
        _end_locked_session(raw, session["username"])
        raise HTTPException(401, UNAUTHENTICATED)
    try:
        ended = admins.change_password(session["username"], body.current, body.new)
    except admins.WrongPassword as exc:
        # The reservation stays counted. At the limit, end the session; the
        # key is cleared only once that has actually happened.
        with _wrong_lock:
            reached = _wrong_current.get(key, 0) >= MAX_WRONG_CURRENT
        if reached:
            _end_locked_session(raw, session["username"])
            raise HTTPException(400, f"{exc} Too many wrong attempts: this session has been "
                                     "ended. Sign in again.") from exc
        raise HTTPException(400, str(exc)) from exc
    except admins.AdminError as exc:
        # The current password was right (WrongPassword is raised first), the
        # new one was refused: proven knowledge, so the guesses are forgiven.
        with _wrong_lock:
            _wrong_current.pop(key, None)
        throttle.ADMIN_LOGIN.succeeded(decision.ticket)
        raise HTTPException(400, str(exc)) from exc
    with _wrong_lock:
        _wrong_current.pop(key, None)
    throttle.ADMIN_LOGIN.succeeded(decision.ticket)
    logplane.write("audit", event="admin_password_changed", actor=f"admin:{session['username']}",
                   fields={"sessions_ended": ended})
    return {"ok": True, "reauth_required": True}
