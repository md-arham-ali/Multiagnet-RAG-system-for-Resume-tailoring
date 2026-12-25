"""
Admin cross-vault access: one specific account's own data, for the admin
only (backend/bugs.md "2026-10-09 (design)" §2's last open piece).

Every route here resolves a `Scope` for ANOTHER account — never the caller's
own — and writes an `admin_data_access` audit entry FIRST, refusing access
if that write fails (§2: "Building a scope for another user's vault writes
an admin_data_access audit entry first. If that audit write fails, access
is refused."). `logplane.write(..., critical=True)` is what makes the
refusal real: an ordinary audit write swallows its own failure so a logging
outage can't break the operation it's recording, but here the write IS the
guard, so a failure has to propagate.

An unknown `profile_id` is **404, not 403**: only the admin can reach this
route at all, so refusing a real "not yours" the same way a nonexistent
account is refused leaks nothing (backend/deps.py's status-code note, and
§2: "an unknown profile_id on an admin-only route is 404, since only the
admin can reach it and nothing leaks"). `profiles.display_for()` is both
that existence check AND the input-validation boundary: `profile_id` never
reaches a filesystem path (`cv_store`'s `CV_UPLOADS_DIR/<profile_id>/`)
unless it already matched one of the handful of server-generated
`p-<8hex>` strings this account layer itself minted.

**Not built here: `GET .../runs`.** D-T2 asked whether to keep the admin's
access to every run through the ordinary routes or replace it. The owner kept
it and had it audited (2026-12-16, C8): those routes record the same
`admin_data_access` line through `backend/admin_reads.py` (DEC-400), which
this module uses too.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException

from backend import admin_reads, cv_store
from backend.auth import profiles
from backend.deps import AdminIdentity, Scope, audit_actor
from backend.routes.profile import visible_entries

router = APIRouter(prefix="/admin/users/{profile_id}")


def _opened_vault(profile_id: str, resource: str, actor: str = "admin") -> Scope:
    """A `Scope` for another account's own vault — `role="user"` always,
    regardless of the caller's own role, since this describes WHOSE data to
    fetch, not who is fetching it (the `AdminIdentity` dependency already
    gates who can reach this route at all). Letting `visible_entries()` see
    `role="admin"` here would make it return *everyone's* entries instead of
    this one account's — the opposite of what a targeted lookup means.
    """
    display = profiles.display_for(profile_id)
    if display is None:
        raise HTTPException(404, "No such account")
    admin_reads.write_access(actor, profile_id, resource)
    return Scope(profile_id=profile_id, role="user")


@router.get("/profile")
def admin_user_profile(profile_id: str, identity: AdminIdentity,
                       authorization: Annotated[str | None, Header()] = None):
    scope = _opened_vault(profile_id, "profile", audit_actor(identity, authorization))
    return {"entries": visible_entries(scope)}


@router.get("/cv")
def admin_user_cv(profile_id: str, identity: AdminIdentity,
                  authorization: Annotated[str | None, Header()] = None):
    scope = _opened_vault(profile_id, "cv", audit_actor(identity, authorization))
    return {"cv": cv_store.current_summary(scope.profile_id)}
