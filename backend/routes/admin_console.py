"""
Admin console backend: `/api/admin/summary`, `/tokens`, `/accounts` - batch
B7 (A9-A18, A26 in `routes/logs.py`, A27). Store logic is in
`backend/auth/store.py` ("admin console" section); this file is the HTTP edge.

| Route                                        | Answers                                               |
|----------------------------------------------|-------------------------------------------------------|
| GET  /admin/summary                          | counts for the tiles and the badge, plus `limits`     |
| GET  /admin/tokens?status=&q=&limit=&cursor= | {tokens, total, next_cursor}; never a secret          |
| POST /admin/tokens                           | 201 {token, token_id, profile_id, identifier, runs_remaining}: the raw token, once |
| POST /admin/tokens/{token_id}/revoke         | {ok, revoked: <row>, had_password}                    |
| POST /admin/tokens/{token_id}/reissue        | {token, token_id, profile_id, identifier, runs_remaining, replaced, had_password}: once |
| GET  /admin/accounts?q=&limit=&cursor=       | {accounts, total, next_cursor}                        |
| POST /admin/accounts/{profile_id}/grant-runs | {ok, profile_id, token_id, runs_remaining}            |
| POST /admin/accounts/{profile_id}/delete     | {ok}; body {confirm: <account name>}; permanent       |

Every route is admin-only through `AdminIdentity`: 401 for no or a dead
credential (the client signs out), 403 for a valid non-admin. 400 a bad
filter, cursor or amount; 404 an unknown token or account; 409 a state
conflict (dead token, name taken, nothing to grant onto) with a plain
sentence in `detail`; 422 a body of the wrong shape.

Audit (B8's actor rule from the first route): `admin:<username>` for a
session, `admin:@token` for the break-glass `ADMIN_TOKEN` (`@` is outside the
username charset, so it cannot collide with an admin named "admin"). A route
that mints a secret writes its line with `critical=True` INSIDE the store
transaction: if the line cannot be written, nothing is minted (503). Grant and
revoke write theirs after the change, best effort, as every other audit line:
a full disk can lose one of those. Lists and the summary are not audited (a
polling console would drown the log).

Token and account rows carry `runs_allowed` beside `runs_remaining`; null means
unknown (DEC-405).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field, StrictInt

from backend import logplane
from backend.auth import profiles, store
from backend.deps import AdminIdentity, audit_actor
from backend.routes.me import run_delete

router = APIRouter(prefix="/admin")

NOT_AUDITED = "Could not record the audit entry, so nothing was issued. Try again."


class IssueToken(BaseModel):
    identifier: str | None = Field(default=None, max_length=256)
    profile_id: str | None = Field(default=None, max_length=64)
    runs: StrictInt


class GrantRuns(BaseModel):
    runs: StrictInt


class DeleteAccount(BaseModel):
    confirm: str = Field(max_length=256)


def _actor(identity: dict, authorization: str | None) -> str:
    """Who did it, from the verified credential (B7 §7.3): `deps.audit_actor`,
    the one rule every route uses since B8."""
    return audit_actor(identity, authorization)


def _no_store(response: Response | None) -> None:
    """Responses here name accounts or carry a raw token once: never cached."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store"


def _refused(exc: store.AuthError) -> HTTPException:
    if isinstance(exc, store.NotFound):
        return HTTPException(404, str(exc))
    if isinstance(exc, store.BadInput):
        return HTTPException(400, str(exc))
    return HTTPException(409, str(exc))


class AuditFailed(Exception):
    """The must-succeed audit line for a minted secret could not be written."""


def _issued_hook(actor: str, runs: int):
    """`before_commit` for a direct issue: a failed line raises, and the store
    rolls the whole mint back (account included). Literal event names, so the
    projection test's scan sees them."""
    def write(record: dict) -> None:
        try:
            logplane.write("audit", event="token_issued", actor=actor,
                           profile_id=record["profile_id"],
                           fields={"token_id": record["id"], "runs": runs}, critical=True)
        except Exception as exc:
            raise AuditFailed() from exc
    return write


def _reissued_hook(actor: str, old_token_id: str):
    """`before_commit` for a reissue; fields as the CLI writes them."""
    def write(record: dict) -> None:
        try:
            logplane.write("audit", event="token_reissued", actor=actor,
                           profile_id=record["profile_id"],
                           fields={"token_id": old_token_id, "new_token_id": record["id"]},
                           critical=True)
        except Exception as exc:
            raise AuditFailed() from exc
    return write


@router.get("/summary")
def admin_summary(identity: AdminIdentity, response: Response = None):
    """A9/A10: `{limits: {max_grant_runs, max_runs_balance}, requests:
    {pending_signup, pending_topup}, tokens: {active, used_up, revoked,
    expired}, accounts, generated_at}`, one snapshot."""
    _no_store(response)
    return store.console_summary()


@router.get("/tokens")
def admin_tokens(identity: AdminIdentity, status: str | None = None, q: str | None = None,
                 limit: int = store.PAGE_DEFAULT, cursor: str | None = None,
                 response: Response = None):
    """A16: newest first; `status` one of active, used-up, revoked, expired."""
    _no_store(response)
    try:
        return store.token_page(status=status, q=q, limit=limit, cursor=cursor)
    except store.AuthError as exc:
        raise _refused(exc) from exc


@router.post("/tokens", status_code=201)
def admin_issue_token(body: IssueToken, identity: AdminIdentity,
                      authorization: Annotated[str | None, Header()] = None,
                      response: Response = None):
    """A11/A12: mint a token for a new name or for an existing account with no
    live token. The raw `token` is in this reply and nowhere else, ever."""
    _no_store(response)
    if (body.identifier is None) == (body.profile_id is None):
        raise HTTPException(422, "Give exactly one of identifier or profile_id.")
    actor = _actor(identity, authorization)
    try:
        result = store.issue_token(identifier=body.identifier, profile_id=body.profile_id,
                                   runs=body.runs,
                                   before_commit=_issued_hook(actor, body.runs))
    except store.AuthError as exc:
        raise _refused(exc) from exc
    except AuditFailed as exc:
        raise HTTPException(503, NOT_AUDITED) from exc
    # Extra pending top-ups on the account's dead tokens were rejected by the
    # issue (only the newest moves): each is a decision, audited like the
    # reject route's, so the account sees it in /logs/mine (#70 item 2).
    for request_id in result.pop("rejected_requests", []):
        logplane.write("audit", event="request_rejected", actor=actor,
                       profile_id=result["profile_id"], fields={"request_id": request_id})
    return result


@router.post("/tokens/{token_id}/revoke")
def admin_revoke_token(token_id: str, identity: AdminIdentity,
                       authorization: Annotated[str | None, Header()] = None,
                       response: Response = None):
    """Ends the token now; the account's password and sessions end with it
    (T10). 404 unknown, 409 already revoked or the break-glass token."""
    _no_store(response)
    actor = _actor(identity, authorization)
    try:
        record = store.revoke_token(token_id, by=actor)
    except store.AuthError as exc:
        raise _refused(exc) from exc
    logplane.write("audit", event="token_revoked", actor=actor,
                   profile_id=record.get("profile_id"), fields={"token_id": token_id})
    # Not `token`: that key means a raw credential shown once (B7 §7.8).
    row = {k: v for k, v in record.items() if k != "had_password"}
    return {"ok": True, "revoked": row, "had_password": record["had_password"]}


@router.post("/tokens/{token_id}/reissue")
def admin_reissue_token(token_id: str, identity: AdminIdentity,
                        authorization: Annotated[str | None, Header()] = None,
                        response: Response = None):
    """A new token on the same account, runs carried over, the old one revoked
    (DEC-221). The raw `token` is shown once. Recovers a lost issue reply."""
    _no_store(response)
    actor = _actor(identity, authorization)
    try:
        record = store.reissue_token(token_id, by=actor,
                                     before_commit=_reissued_hook(actor, token_id))
    except store.AuthError as exc:
        raise _refused(exc) from exc
    except AuditFailed as exc:
        raise HTTPException(503, NOT_AUDITED) from exc
    return {"token": record["token"], "token_id": record["id"], "profile_id": record["profile_id"],
            "identifier": record["identifier"], "runs_remaining": record["runs_remaining"],
            "replaced": token_id, "had_password": record["had_password"]}


@router.get("/accounts")
def admin_accounts(identity: AdminIdentity, q: str | None = None,
                   limit: int = store.PAGE_DEFAULT, cursor: str | None = None,
                   response: Response = None):
    """A27: read-only account list, one secret-free row builder."""
    _no_store(response)
    try:
        return store.account_page(q=q, limit=limit, cursor=cursor)
    except store.AuthError as exc:
        raise _refused(exc) from exc


@router.post("/accounts/{profile_id}/grant-runs")
def admin_grant_runs(profile_id: str, body: GrantRuns, identity: AdminIdentity,
                     authorization: Annotated[str | None, Header()] = None,
                     response: Response = None):
    """A18: 1..50 runs onto the account's one live token (409 if none or
    several; 409 past 10,000)."""
    _no_store(response)
    actor = _actor(identity, authorization)
    try:
        result = store.grant_runs(profile_id, body.runs)
    except store.AuthError as exc:
        raise _refused(exc) from exc
    logplane.write("audit", event="runs_granted", actor=actor, profile_id=profile_id,
                   fields={"token_id": result["token_id"], "runs": body.runs})
    return result


@router.post("/accounts/{profile_id}/delete")
def admin_delete_account(profile_id: str, body: DeleteAccount, identity: AdminIdentity,
                         authorization: Annotated[str | None, Header()] = None,
                         response: Response = None):
    """Delete a user's account and everything in it, for good (DEC-402). The
    admin types the account's name; an account with no name takes its id."""
    _no_store(response)
    if profile_id == store.ADMIN_PROFILE_ID:
        raise HTTPException(403, "The admin account can't be deleted here.")
    display = profiles.display_for(profile_id)
    if display is None:
        raise HTTPException(404, "No such account.")
    if " ".join(body.confirm.split()) != (" ".join(display.split()) or profile_id):
        raise HTTPException(400, "The name does not match this account.")
    return run_delete(profile_id, _actor(identity, authorization))
