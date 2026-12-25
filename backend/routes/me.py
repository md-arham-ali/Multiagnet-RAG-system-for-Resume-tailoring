"""
The caller's own data, as one zip (design "2026-10-09 (design)" §6, D-T6).

Everything here is the account's own: built from `scope.profile_id` and
nothing else in the request. The one deliberate subtlety is that an **admin
exporting itself gets only its own data** - `visible_entries` and
`registry.owns()` both widen for role "admin", which is right for an admin
tool and wrong for "export my account", so this route builds a `Scope` with
role "user" over its own `profile_id`, the same move `routes/admin.py` makes
for the opposite reason (there it narrows an admin to one user's vault; here
it narrows the admin to its own).

The destructive half of §6 is `POST /me/delete` below: the user proves it is
them, and `backend/account_delete.py` does the work (DEC-402).

No secret ever enters the zip: not the bearer token, not an API key. The
account file carries the account's own ids and counts, which the caller
already sees on `/auth/me`.
"""

from __future__ import annotations

import io
import json
import logging
import zipfile
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

import config
from backend import account_delete, cv_store, logplane
from backend.auth import store, throttle, user_accounts
from backend.deps import (Caller, Identity, Scope, ScopeError, UserIdentity, audit_actor, bearer_of,
                          client_host, contained_path)
from backend.routes import user_auth
from backend.routes.profile import visible_entries
from backend.runs import registry
from learning.store import account_memory

log = logging.getLogger("backend")

router = APIRouter(prefix="/me")

# A zip is built in memory, so it has to have a ceiling: CV PDFs are capped at
# 5 MB each (routes/cv.py) and nothing else here is large, but a long-lived
# account with many saved CVs should fail loudly rather than take the process
# down. 413 is the same answer an oversized upload gets.
MAX_EXPORT_BYTES = 64 * 1024 * 1024


def _own_scope(scope: Scope) -> Scope:
    """This account, as a plain user - see the module docstring."""
    return Scope(profile_id=scope.profile_id, role="user")


def _add(zf: zipfile.ZipFile, name: str, data: bytes, budget: list[int]) -> None:
    budget[0] += len(data)
    if budget[0] > MAX_EXPORT_BYTES:
        raise HTTPException(413, "This account's data is too large to export in one file.")
    zf.writestr(name, data)


def _json_bytes(value) -> bytes:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str).encode("utf-8")


@router.get("/export")
def export_account(scope: Caller, identity: Identity,
                   authorization: Annotated[str | None, Header()] = None):
    """Everything this account owns, as `application/zip`."""
    own = _own_scope(scope)
    budget = [0]
    buf = io.BytesIO()
    when = datetime.now(timezone.utc)

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        _add(zf, "account.json", _json_bytes({
            "profile_id": scope.profile_id,
            "identifier": identity["identifier"],
            "role": identity["role"],
            "runs_remaining": identity.get("runs_remaining"),
            "exported_at": when.isoformat(),
        }), budget)

        # Build Profile entries, this account's own only.
        _add(zf, "profile_entries.json", _json_bytes(visible_entries(own)), budget)

        # The CV index and every PDF still on disk under it.
        index = cv_store.export_index(scope.profile_id)
        if index:
            _add(zf, "cv/index.json", _json_bytes(index), budget)
            for name, data in cv_store.export_files(scope.profile_id):
                _add(zf, f"cv/{name}", data, budget)

        # Run trails this account owns, and the CVs saved out of them. The
        # export paths come from each run's own record (registry.current_export),
        # not from guessing the outputs folder's name for this owner.
        for record in registry.records_for_owner(scope.profile_id):
            run_id = record.get("id") or "unknown"
            _add(zf, f"runs/{run_id}.json", _json_bytes(record), budget)
            for fmt, relative in (registry.current_export(record) or {}).items():
                try:
                    path = contained_path(config.OUTPUTS_DIR, str(relative))
                except ScopeError:
                    continue  # a record naming a path outside OUTPUTS_DIR is not exported
                if path.is_file():
                    _add(zf, f"documents/{path.name}", path.read_bytes(), budget)

        # What this account's runs taught the agents: its own lines and notes
        # (132.D1, DEC-420). Never the shared examples.
        try:
            memory = account_memory(scope.profile_id)
        except (OSError, ValueError) as exc:
            # One damaged line must not cost the account everything else here,
            # and must not pass for "nothing saved" either.
            log.error("agent memory of %s is unreadable: %s", scope.profile_id, type(exc).__name__)
            memory = {"error": "This part of your data is damaged and could not be read. Ask an admin."}
        if memory:
            _add(zf, "agent_memory.json", _json_bytes(memory), budget)

        # The saved UI state (B5 U12), when the account has one (#145.8).
        state = user_accounts.get_state(scope.profile_id)
        if state.get("updated") is not None:
            _add(zf, "ui_state.json", _json_bytes(state), budget)

        # The account's own audit trail, exactly as /logs/mine projects it:
        # no `actor`, no content, nothing another account can be read out of.
        _add(zf, "logs.json", _json_bytes(logplane.for_user(scope.profile_id, limit=None)), budget)

    logplane.write("audit", event="account_exported", actor=audit_actor(identity, authorization),
                    profile_id=scope.profile_id, fields={"bytes": budget[0]})
    filename = f"export_{scope.profile_id}_{when:%Y-%m-%d}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        # no-store (B11, threat model row 28): the whole vault in one reply.
        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                 "Cache-Control": "no-store"},
    )


RUN_STILL_ENDING = "A run is still finishing its current step. Nothing was deleted yet. Try again in a minute."
DELETE_STOPPED = "The account could not be fully deleted. Try again: it continues where it stopped."


class DeleteMe(BaseModel):
    # No `max_length`: a 422 would echo the secret back (user_auth.py).
    password: str | None = None
    token: str | None = None


def run_delete(profile_id: str, actor: str) -> dict:
    """`account_delete.delete_account` with its refusals as HTTP. Shared with
    the admin console's route, so both answer alike."""
    try:
        account_delete.delete_account(profile_id, actor)
    except store.NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except account_delete.AlreadyClosing:
        raise HTTPException(409, user_accounts.CLOSING) from None
    except account_delete.RunStillEnding:
        raise HTTPException(503, RUN_STILL_ENDING) from None
    except account_delete.DeleteFailed as exc:
        raise HTTPException(503, DELETE_STOPPED) from exc
    return {"ok": True}


@router.post("/delete")
def delete_my_account(body: DeleteMe, identity: UserIdentity, request: Request = None,
                      authorization: Annotated[str | None, Header()] = None):
    """Delete the caller's own account, for good. Signed in with a password:
    `{"password"}` again. Signed in with a token: `{"token"}`, pasted again. A
    wrong one is 400, never 401, so a typo does not sign the user out."""
    raw = bearer_of(authorization)
    signed_in, _ = store.check_token(raw)
    if signed_in is None or signed_in.get("profile_id") != identity["profile_id"]:
        raise HTTPException(401, user_auth.UNAUTHENTICATED)
    if signed_in.get("via") == "session":
        if not body.password:
            raise HTTPException(400, "Enter your password.")
        refusal = user_auth.prove_password(raw, identity, body.password, request)
        if refusal is not None:
            return refusal
    else:
        if not body.token:
            raise HTTPException(400, "Paste your access token.")
        decision = throttle.TOKEN_LOGIN.begin(None, client_host(request))
        if not decision.allowed:
            return user_auth._refused(decision, actor="account", route="account_delete",
                                      profile_id=identity["profile_id"])
        given, _ = store.check_token(body.token.strip())
        if (given is None or given.get("via") == "session"
                or given.get("profile_id") != identity["profile_id"]):
            raise HTTPException(400, "That is not this account's access token.")
    return run_delete(identity["profile_id"], audit_actor(identity, authorization))
