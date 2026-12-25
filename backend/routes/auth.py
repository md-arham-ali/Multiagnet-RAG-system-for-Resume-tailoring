"""
Access-token lifecycle: request -> admin approves -> token -> login.

Response shapes are fixed by the frontend that already consumes them; see
backend/bugs.md "Routes" for the table. In particular `runs_remaining` must be
null for admin, and /auth/requests must return ALL requests (the admin UI does
its own pending/resolved split).

Every route here writes an `audit` log-plane entry (backend/logplane.py,
backend/bugs.md "2026-10-09 (design)" §5) — `actor` is one of "account" (the
caller acting on their own behalf), `admin:<username>` / `admin:@token`
(approve/reject; named since B8, `deps.audit_actor`), or "anonymous"
(request-access, and a login that never resolved to anyone). `profile_id` is
the account the entry is ABOUT, which for `approve` is the newly
approved/topped-up account, not the admin doing the approving.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend import logplane
from backend.auth import store, throttle
from backend.deps import AdminIdentity, Identity, audit_actor, client_host, require_auth

router = APIRouter(prefix="/auth")


class _AuditFailed(Exception):
    """A must-succeed audit line could not be written (approve, B8)."""


class AccessRequest(BaseModel):
    identifier: str
    note: str = ""


class TopupRequest(BaseModel):
    note: str = ""


class LoginRequest(BaseModel):
    token: str


def _throttled(decision) -> JSONResponse:
    """429 `{detail, retry_after}` + `Retry-After` (B5 §5): never 401/403."""
    if decision.audit:
        logplane.write("audit", event="throttled", actor="anonymous", fields=decision.audit)
    return JSONResponse(status_code=429,
                        content={"detail": "Too many attempts. Try again later.",
                                 "retry_after": decision.retry_after},
                        headers={"Retry-After": str(decision.retry_after)})


@router.post("/request-access")
def request_access(body: AccessRequest, request: Request = None):
    """Open to the world — store.create_request carries the input floor.

    The token-only sign-up, kept beside `/user/register` during the bridge
    (T3, B5 spec §4). Throttled per address per hour since B5. Its answers
    are unchanged, the 400 for a name already waiting included (pinned by
    `test_request_access_is_open_but_floored`): spec §13.6's generic 200 was
    not taken for this route; `/user/register` gives it."""
    decision = throttle.REQUEST_ACCESS.begin(None, client_host(request))
    if not decision.allowed:
        return _throttled(decision)
    try:
        record = store.create_request(body.identifier, body.note)
    except store.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc
    logplane.write("audit", event="request_access", actor="anonymous",
                    fields={"request_id": record["id"]})
    return record


@router.post("/request-more")
def request_more(body: TopupRequest, identity: Identity):
    """Authenticated top-up: more runs on the caller's OWN existing account.

    The identifier-takeover/re-issue fix (backend/bugs.md "2026-10-09
    (design)" §1, October scoping §5 items 1+4): this never mints a token,
    and the account it tops up comes from the caller's own bearer token, not
    from a typed name the way `/request-access` works. Use this instead of
    `/request-access` for "I already have an account and want more runs" —
    the frontend's Account.jsx "request more runs" button currently calls
    the wrong one; flagged to the frontend side, not changed here.
    """
    try:
        record = store.create_topup_request(identity, body.note)
    except store.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc
    logplane.write("audit", event="request_more", actor="account",
                    profile_id=identity["profile_id"], fields={"request_id": record["id"]})
    return record


@router.post("/login")
def login(body: LoginRequest, request: Request = None):
    """401 here is expected and is suppressed from the global logout handler.
    Per-address call limit since B5 (a token cannot be guessed; this bounds
    load only)."""
    decision = throttle.TOKEN_LOGIN.begin(None, client_host(request))
    if not decision.allowed:
        return _throttled(decision)
    # Stripped like the Bearer header is (deps.require_auth), so a token pasted
    # with a trailing newline works for a non-UI client too (#63, DEC-297).
    token = body.token.strip()
    record, reason = store.check_token(token)
    if record is None:
        # The reason ("unknown" | "revoked" | "expired") goes into the audit line
        # only - the admin's view; `login_failed` shows users no fields - never
        # into the response, which stays identical for all three (B3, S11).
        logplane.write("audit", event="login_failed", actor="anonymous", fields={"reason": reason})
        raise HTTPException(401, "That token is not valid")
    identity = store.identity_of(record)
    # B8 (S13): an admin credential pasted here is named, not called "account".
    logplane.write("audit", event="login_ok", actor=audit_actor(identity, f"Bearer {token}"),
                   profile_id=identity["profile_id"])
    return identity


@router.get("/me")
def me(identity: Identity):
    return identity


@router.get("/requests")
def list_requests(identity: AdminIdentity, status: str | None = None, kind: str | None = None):
    """Every request, newest first. B7 (A13): `?status=pending|approved|rejected`
    and `?kind=signup|topup` narrow it; an unknown value is 400, never an empty
    list. With neither, the answer is exactly what it always was (the admin UI
    splits pending/resolved itself)."""
    if status is None and kind is None:
        return {"requests": store.list_requests()}
    try:
        return {"requests": store.filter_requests(status=status, kind=kind)}
    except store.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/requests/{request_id}/approve")
def approve(request_id: str, identity: AdminIdentity, response: Response = None,
            authorization: Annotated[str | None, Header()] = None):
    """A token-only sign-up returns the raw token exactly once — it is never
    retrievable again.

    A sign-up that carried a password (B5) returns no token at all:
    `{ok, status: "approved", password_account: true, id, identifier,
    profile_id, runs_remaining}`; the person signs in with their password.

    `Cache-Control: no-store` since B7 (§7.8): the reply may carry a raw token."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    actor = audit_actor(identity, authorization)

    # profile_id is the newly approved/topped-up account's own — the entry is
    # about THEM, not about the admin who clicked approve (that's `actor`).
    # Written inside the approval's transaction and must succeed (B8, as B7's
    # issue/reissue): a failed line rolls the approval back, so a raw token is
    # never handed out unaudited.
    def audited(result: dict) -> None:
        try:
            logplane.write("audit", event="request_approved", actor=actor,
                           profile_id=result.get("profile_id"),
                           fields={"request_id": request_id}, critical=True)
        except Exception as exc:
            raise _AuditFailed() from exc

    try:
        return store.approve_request(request_id, before_commit=audited)
    except store.NoSuchRequest as exc:
        raise HTTPException(404, str(exc)) from exc
    except store.AuthError as exc:
        raise HTTPException(409, str(exc)) from exc
    except _AuditFailed as exc:
        raise HTTPException(503, "Could not record the audit entry, so nothing was approved. "
                                 "Try again.") from exc


@router.post("/requests/{request_id}/reject")
def reject(request_id: str, identity: AdminIdentity,
           authorization: Annotated[str | None, Header()] = None):
    try:
        record = store.reject_request(request_id)
    except store.NoSuchRequest as exc:
        raise HTTPException(404, str(exc)) from exc
    except store.AuthError as exc:
        raise HTTPException(409, str(exc)) from exc
    # profile_id is the account the decision was about, not the admin who made
    # it (that's `actor`) - the same rule `approve` just above follows. A
    # top-up keeps its `token_id` through the rejection now
    # (bugs_audit_fixed.md #70 item 2), so there is an account to name; a
    # rejected signup has none, and None is the honest record.
    logplane.write("audit", event="request_rejected", actor=audit_actor(identity, authorization),
                    profile_id=store.profile_id_for_token(record.get("token_id")),
                    fields={"request_id": request_id})
    return record
