"""
User accounts with passwords: `/api/user/*` - batch B5 (U1, U4, U5, U6, U10,
U12, T1, S10 user side, S15). Store logic lives in `backend/auth/store.py`
(sign-up, login, the session -> credit token step) and
`backend/auth/user_accounts.py` (passwords, sessions, state); this file is the
HTTP edge only.

| Route                    | Auth            | Answers                                           |
|--------------------------|-----------------|---------------------------------------------------|
| GET  /user/policy        | open            | password and name limits for the sign-up form     |
| POST /user/register      | open            | 200 {ok, status:"pending"} whatever the name      |
| POST /user/login         | open            | {session, expires_at, identity} / one generic 401 |
| POST /user/logout        | any bearer      | always 200 {ok}                                   |
| GET  /user/me            | user            | identity + via, expires_at, has_password          |
| POST /user/password      | user            | set (token holder) or change (session)            |
| GET  /user/state         | user            | {state, updated}                                  |
| PUT  /user/state         | user            | {updated}; 422 over 4096 bytes                    |

Status rules (`backend/deps.py`): 401 only for a dead credential; 403 for the
admin on a user route; 429 `{detail, retry_after}` + `Retry-After` from a
throttle, never 401/403. No password field carries a pydantic `max_length`:
FastAPI's 422 echoes the offending input back, which would put the password in
the response body (spec §10); limits are checked in code with a fixed sentence.
Transport is the bearer header, as for `/admin/*` (CSRF and cookies are B6).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend import logplane
from backend.auth import crypto, profiles, store, throttle, user_accounts
from backend.deps import UserIdentity, bearer_of, client_host

log = logging.getLogger("backend")

router = APIRouter(prefix="/user")

LOGIN_FAILED = "Wrong name or password."
TOO_MANY = "Too many attempts. Try again later."
UNAUTHENTICATED = "Invalid or missing access token"   # byte-identical to deps.py (DEC-205)

# Wrong current passwords per SESSION on /user/password, as /admin/password
# (DEC-222): a stolen session must not be a free oracle for the real password.
# At the limit the session is ended. In memory, one uvicorn worker.
MAX_WRONG_CURRENT = 3
_wrong_current: dict[str, int] = {}
_wrong_lock = threading.Lock()
_MAX_TRACKED = 4096


# A name cap at the model (no KDF runs for a 422, so it is no free guess; and
# the 422 handler no longer echoes input). 256 = the throttle's name cut.
_NAME_MAX = 256


class Register(BaseModel):
    identifier: str = Field(max_length=_NAME_MAX)
    password: str
    note: str = ""


class Login(BaseModel):
    identifier: str = Field(max_length=_NAME_MAX)
    password: str


class PasswordSet(BaseModel):
    new: str
    current: str | None = None


class StateBody(BaseModel):
    state: dict


def _too_many(retry_after: int) -> JSONResponse:
    return JSONResponse(status_code=429, content={"detail": TOO_MANY, "retry_after": retry_after},
                        headers={"Retry-After": str(retry_after)})


def _refused(decision, actor: str = "anonymous", route: str | None = None,
             profile_id: str | None = None) -> JSONResponse:
    """The 429 for a throttle refusal, audited once per key per window. A
    signed-in caller's line names its account (B8: `account` + profile_id)."""
    if decision.audit:
        fields = {**decision.audit, **({"route": route} if route else {})}
        logplane.write("audit", event="throttled", actor=actor, profile_id=profile_id,
                       fields=fields)
    return _too_many(decision.retry_after)


@router.get("/policy")
def user_policy():
    """Open: the sign-up form shows these before anyone is signed in."""
    return user_accounts.policy()


@router.post("/register")
def user_register(body: Register, request: Request = None):
    """U1 + U4 + T1. Queues a sign-up with a password; never signs in.

    The same `200 {ok, status: "pending"}` for a free name, a name already
    waiting and a name that is already an account (spec §4 "registration
    oracle: generic", §13.5): only an admin learns which. 400 only for what the
    typed strings alone decide; 503 when the review queue is full."""
    decision = throttle.USER_REGISTER.begin(None, client_host(request))
    if not decision.allowed:
        return _refused(decision)
    try:
        record = store.register_password_request(body.identifier, body.password, body.note)
    except store.QueueFull as exc:
        raise HTTPException(503, str(exc)) from exc
    except store.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc
    logplane.write("audit", event="account_registered", actor="anonymous",
                   fields={"request_id": record["id"]})
    return {"ok": True, "status": "pending"}


@router.post("/login")
def user_login(body: Login, request: Request = None, response: Response = None):
    """U1/U10. `{session, expires_at, identity}`; `session` is shown once and
    sent back as `Authorization: Bearer <session>`. Every failure is the same
    401 (the frontend exempts this route from its global sign-out). Throttled
    per name before the KDF (U5), and per address (U6). Never cached (B7 §7.8)."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    decision = throttle.USER_LOGIN.begin(body.identifier, client_host(request))
    if not decision.allowed:
        return _refused(decision)
    result, reason = store.user_login(body.identifier, body.password,
                                      request.headers.get("user-agent") if request is not None else None)
    if result is None:
        # No name in the line: a password is often typed into the name box.
        # `reason` is for the admin only (this event is never shown to a user),
        # so a revoked-credit lockout can be told from a wrong password (§6).
        logplane.write("audit", event="user_login_failed", actor="anonymous",
                       fields={"reason": reason})
        raise HTTPException(401, LOGIN_FAILED)
    throttle.USER_LOGIN.succeeded(decision.ticket)
    logplane.write("audit", event="user_login_ok", actor="account",
                   profile_id=result["identity"]["profile_id"])
    return result


@router.post("/logout")
def user_logout(authorization: Annotated[str | None, Header()] = None):
    """Ends the presented user session. Needs no valid session and answers the
    same either way, so a stale browser copy can always be cleared. A token
    (not a session) is left alone: there is nothing to end."""
    # One step (B8): the account is read from the row this call deleted, so an
    # expired session's logout is still one line, named.
    profile_id = user_accounts.logout_named(bearer_of(authorization))
    if profile_id is not None:
        logplane.write("audit", event="user_logout", actor="account", profile_id=profile_id)
    return {"ok": True}


@router.get("/me")
def user_me(identity: UserIdentity, authorization: Annotated[str | None, Header()] = None):
    """The `/auth/me` identity plus how it signed in. `via` is "session" or
    "token"; `expires_at` is the session's end (null for a token);
    `has_password` lets the Account page offer "set" or "change"."""
    record, _ = store.check_token(bearer_of(authorization))
    if record is None:
        raise HTTPException(401, UNAUTHENTICATED)
    via = record.get("via", "token")
    return {**identity, "via": via, "expires_at": record.get("session_expires_at"),
            "has_password": user_accounts.has_password(identity["profile_id"])}


def _end_locked_session(raw: str, profile_id: str) -> None:
    """End a session that hit MAX_WRONG_CURRENT; clear its count only once the
    row is really gone (the /admin/password rule)."""
    try:
        ended = user_accounts.logout(raw)
    except Exception as exc:
        log.warning("could not end a locked user session: %s", exc)
        return
    with _wrong_lock:
        _wrong_current.pop(crypto.hash_secret(raw), None)
    # One line per session ended (B8), as /admin/password does.
    if ended:
        logplane.write("audit", event="user_session_locked", actor="account", profile_id=profile_id)


def prove_password(raw: str, identity: dict, password: str, request) -> JSONResponse | None:
    """Check a session holder's password before something permanent (`POST
    /me/delete`). None when it is right, a 429 to return when throttled; raises
    400 for a wrong one. Same name throttle and same three guesses per session
    as `/user/password`: a second door must not give a stolen session more."""
    profile_id = identity["profile_id"]
    decision = throttle.USER_LOGIN.begin(identity["identifier"], client_host(request))
    if not decision.allowed:
        return _refused(decision, actor="account", route="account_delete", profile_id=profile_id)
    sid = crypto.hash_secret(raw)
    with _wrong_lock:
        if len(_wrong_current) >= _MAX_TRACKED:
            _wrong_current.clear()
        guesses = _wrong_current.get(sid, 0) + 1
        if guesses <= MAX_WRONG_CURRENT:
            _wrong_current[sid] = guesses
    if guesses > MAX_WRONG_CURRENT:
        throttle.USER_LOGIN.release(decision.ticket)   # no guess was made
        _end_locked_session(raw, profile_id)
        raise HTTPException(401, UNAUTHENTICATED)
    stored = user_accounts.password_hash(profile_id)
    if stored is not None and crypto.check_password(password, stored):
        with _wrong_lock:
            _wrong_current.pop(sid, None)
        throttle.USER_LOGIN.succeeded(decision.ticket)
        return None
    if guesses == MAX_WRONG_CURRENT:
        _end_locked_session(raw, profile_id)
        raise HTTPException(400, "The password is not correct. Too many wrong attempts: this "
                                 "session has been ended. Sign in again.")
    raise HTTPException(400, "The password is not correct.")


@router.post("/password")
def user_password(body: PasswordSet, identity: UserIdentity, request: Request = None,
                  authorization: Annotated[str | None, Header()] = None):
    """Two cases, by how the caller signed in:

    - **Session** (a password account): change it. `current` is required and
      checked; a wrong one counts against the login door's per-name throttle
      and against a 3-guess limit on this session (then the session ends).
      Success ends EVERY session of the account: `reauth_required: true`.
    - **Token** (an account made before passwords): set the FIRST password
      (spec §13.12: the token already grants the account). 409 if one is
      already set; changing it needs the current one in a session. The
      conservative reading of §4 vs §13.12 [OPEN]: a token never resets a
      password; the CLI's `user-passwd` does.
    """
    raw = bearer_of(authorization)
    profile_id = identity["profile_id"]
    # Branch on how THIS request authenticated, resolved once (B5 review): a
    # second session lookup that found the session gone (expired, or ended in
    # another tab) used to fall into the token branch and answer 409.
    record, _ = store.check_token(raw)
    if record is None or record.get("profile_id") != profile_id:
        raise HTTPException(401, UNAUTHENTICATED)
    if record.get("via") != "session":
        key = profiles.key_for(profile_id)
        if key is None or ":" in key:
            raise HTTPException(400, "This account cannot have a password: it has no sign-in name.")
        # The cheap refusals first, so they spend none of the shared budget.
        if user_accounts.has_password(profile_id):
            raise HTTPException(409, "This account already has a password. Sign in with it to change it.")
        try:
            crypto.check_password_policy(body.new)
        except crypto.PasswordError as exc:
            raise HTTPException(400, str(exc)) from exc
        # Nothing is guessed here, but each set runs one KDF (§13.12: throttled).
        decision = throttle.PASSWORD_SET.begin(None, client_host(request))
        if not decision.allowed:
            return _refused(decision, actor="account", profile_id=profile_id)
        try:
            user_accounts.set_first_password(profile_id, body.new, record["id"])
        except user_accounts.CredentialGone as exc:
            raise HTTPException(401, UNAUTHENTICATED) from exc
        except user_accounts.AlreadySet as exc:
            raise HTTPException(409, str(exc)) from exc
        except user_accounts.AccountError as exc:
            raise HTTPException(400, str(exc)) from exc
        logplane.write("audit", event="user_password_set", actor="account", profile_id=profile_id)
        return {"ok": True, "reauth_required": False}

    if not body.current:
        raise HTTPException(400, "Enter your current password.")
    decision = throttle.USER_LOGIN.begin(identity["identifier"], client_host(request))
    if not decision.allowed:
        return _refused(decision, actor="account", route="user_password", profile_id=profile_id)
    sid = crypto.hash_secret(raw)
    with _wrong_lock:
        if len(_wrong_current) >= _MAX_TRACKED:
            _wrong_current.clear()
        locked = _wrong_current.get(sid, 0) >= MAX_WRONG_CURRENT
        if not locked:
            _wrong_current[sid] = _wrong_current.get(sid, 0) + 1
    if locked:
        throttle.USER_LOGIN.release(decision.ticket)   # no guess was made
        _end_locked_session(raw, profile_id)
        raise HTTPException(401, UNAUTHENTICATED)
    try:
        ended = user_accounts.change_password(profile_id, body.current, body.new)
    except user_accounts.WrongPassword as exc:
        with _wrong_lock:
            reached = _wrong_current.get(sid, 0) >= MAX_WRONG_CURRENT
        if reached:
            _end_locked_session(raw, profile_id)
            raise HTTPException(400, f"{exc} Too many wrong attempts: this session has been "
                                     "ended. Sign in again.") from exc
        raise HTTPException(400, str(exc)) from exc
    except user_accounts.AccountError as exc:
        # The current password was right (WrongPassword is raised first):
        # proven knowledge, so the guesses are forgiven.
        with _wrong_lock:
            _wrong_current.pop(sid, None)
        throttle.USER_LOGIN.succeeded(decision.ticket)
        raise HTTPException(400, str(exc)) from exc
    with _wrong_lock:
        _wrong_current.pop(sid, None)
    throttle.USER_LOGIN.succeeded(decision.ticket)
    logplane.write("audit", event="user_password_changed", actor="account", profile_id=profile_id,
                   fields={"sessions_ended": ended})
    return {"ok": True, "reauth_required": True}


@router.get("/state")
def user_state_get(identity: UserIdentity):
    """U12. The account's saved UI state (`{}` and `updated: null` if none)."""
    return user_accounts.get_state(identity["profile_id"])


# #146.2: every save wrote an audit line, so a client looping on PUT /state
# grew the log every log query and /me/export reads. The row itself is one
# upsert of at most 4 KB; only the log line is rationed: at most one per
# account per window (owner_decisions T33). In memory, so a restart may log
# one extra line.
STATE_AUDIT_WINDOW_SECONDS = 600
_state_audited: dict[str, float] = {}
_state_audit_lock = threading.Lock()


def _state_audit_due(profile_id: str) -> bool:
    now = time.monotonic()
    with _state_audit_lock:
        last = _state_audited.get(profile_id)
        if last is not None and now - last < STATE_AUDIT_WINDOW_SECONDS:
            return False
        _state_audited[profile_id] = now
        if len(_state_audited) > 10_000:   # drop expired entries now and then
            for key in [k for k, t in _state_audited.items() if now - t >= STATE_AUDIT_WINDOW_SECONDS]:
                _state_audited.pop(key, None)
        return True


@router.put("/state")
def user_state_put(body: StateBody, identity: UserIdentity):
    """U12. Replaces the saved state. 422 over 4096 bytes of stored JSON.
    Audited at most once per account per STATE_AUDIT_WINDOW_SECONDS."""
    try:
        saved = user_accounts.put_state(identity["profile_id"], body.state)
    except user_accounts.AccountError as exc:
        raise HTTPException(422, str(exc)) from exc
    if _state_audit_due(identity["profile_id"]):
        logplane.write("audit", event="user_state_saved", actor="account",
                       profile_id=identity["profile_id"], fields={"bytes": saved["bytes"]})
    return {"updated": saved["updated"]}
