"""
Auth dependencies.

Status codes are load-bearing here. The frontend installs a global 401 handler
(`api.js` -> `AuthContext`) that logs the user out of the whole app on ANY 401
from any route except /auth/login and the boot /auth/me. So:

    401  this token is missing, malformed, or unknown   -> ends the session
    403  the token is fine, but not for THIS            -> fails one request

Never use 401 for "wrong role", "not your run", or "out of runs": that would
sign a legitimate user out over a single refused action.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Header, HTTPException

from backend.auth import store, user_accounts


class ScopeError(Exception):
    """A path that fell outside its scope root. Routes turn this into 403 —
    same discipline as every other ownership failure (backend/bugs.md
    "2026-10-09 (design)" §2: "not yours" is 403, never 401)."""


def contained_path(root: Path, *parts: str) -> Path:
    """Join `parts` onto `root`, resolved, and refuse anything that climbs
    outside it.

    The same containment `backend/routes/kb.py`'s `kb_file()` already does
    inline (`path.is_relative_to(store_dir)`) — pulled out here so every
    other profile_id/run_id/cv_id-keyed lookup can share one checked
    implementation instead of re-deriving its own resolve()+check (§2: "the
    same containment as the kb_file hardening... a crafted run_id or cv_id
    cannot climb out"). `root` itself is never created or validated here —
    callers pass an existing config.*_DIR constant.
    """
    base = root.resolve()
    candidate = (base / Path(*parts)).resolve()
    if not candidate.is_relative_to(base):
        raise ScopeError(f"path escapes its root: {parts!r}")
    return candidate


@dataclass(frozen=True)
class Scope:
    """The account a route is allowed to touch, resolved once from the
    verified token alone — never from a path, query or body value
    (backend/bugs.md "2026-10-09 (design)" §2).

    Deliberately thin: `profile_id` is the only thing storage calls need to
    find the right subtree, and `role` lets a route special-case admin
    without a second `Depends(require_admin)` lookup. `role` grants nothing
    by itself here — an admin route that needs to reach ANOTHER account's
    data goes through its own dependency once one exists (§2's
    `/api/admin/users/{profile_id}/...`, not built yet: it also needs an
    audit-write-first guarantee this type alone can't make, since the log
    plane is §5, a later item).
    """

    profile_id: str
    role: str

    def own(self, root: Path, *parts: str) -> Path:
        """This scope's own subtree under `root` — `root/<profile_id>/parts`,
        contained. The shape every profile_id-keyed store function already
        uses (`config.CV_UPLOADS_DIR/{owner}/cv/`, etc.); this just adds the
        containment check most of them don't have yet."""
        return contained_path(root, self.profile_id, *parts)


def require_scope(identity: Annotated[dict, Depends(require_auth)]) -> Scope:
    """Every route that reaches profile_id-keyed storage should depend on
    this instead of pulling `identity["profile_id"]` by hand.

    Fails closed: `require_auth` already guarantees `profile_id` on every
    identity (backend/auth/store.identity_of, since §1) — this is only the
    one place that would notice if that contract were ever broken, rather
    than handing out a scope keyed on `None`.
    """
    profile_id = identity.get("profile_id")
    if not profile_id:
        raise RuntimeError("require_auth returned an identity with no profile_id")
    return Scope(profile_id=profile_id, role=identity["role"])


def _identity_or_401(raw: str | None) -> dict:
    record = store.resolve_token(raw)
    if record is None:
        raise HTTPException(401, "Invalid or missing access token")
    return store.identity_of(record)


def require_auth(authorization: Annotated[str | None, Header()] = None) -> dict:
    """Resolve `Authorization: Bearer <token>` to an identity, else 401."""
    if not authorization:
        raise HTTPException(401, "Invalid or missing access token")
    scheme, _, raw = authorization.partition(" ")
    if scheme.lower() != "bearer" or not raw.strip():
        raise HTTPException(401, "Invalid or missing access token")
    identity = _identity_or_401(raw.strip())
    if user_accounts.is_closing(identity.get("profile_id")):
        # 409, not 401: if the delete stops part way, the person must still be
        # signed in to press it again (DEC-402).
        raise HTTPException(409, user_accounts.CLOSING)
    return identity


def require_admin(identity: Annotated[dict, Depends(require_auth)]) -> dict:
    """403, not 401 — the token is valid, it just isn't an admin's."""
    if identity["role"] != "admin":
        raise HTTPException(403, "Admin access required")
    return identity


def bearer_of(authorization: str | None) -> str | None:
    """The raw credential in an `Authorization: Bearer` header, else None."""
    scheme, _, raw = (authorization or "").partition(" ")
    return raw.strip() if scheme.lower() == "bearer" and raw.strip() else None


def is_break_glass(raw: str | None) -> bool:
    """Is this bearer the shared `ADMIN_TOKEN`? Compared exactly as
    `store.check_token` does, without opening the database."""
    import secrets
    import config
    if not raw or not config.ADMIN_TOKEN:
        return False
    return secrets.compare_digest(raw.encode("utf-8", "surrogatepass"),
                                  config.ADMIN_TOKEN.encode("utf-8"))


def audit_actor(identity: dict | None, authorization: str | None = None) -> str:
    """The audit `actor` for a verified caller (B8, S13): one rule for every
    route, never a caller-typed value.

    - an admin session: `admin:<username>` (the verified session's name);
    - the break-glass `ADMIN_TOKEN`: `admin:@token` (`@` is refused in admin
      names, so the two cannot collide);
    - any user account: `account`, with the account in the entry's
      `profile_id` (the verified principal; the word stays as before, pinned
      by the owner's tests);
    - nobody resolved: `anonymous`.

    The identity alone cannot tell break-glass from a session named "admin"
    (`identity_of` keeps 5 pinned keys), so the route passes its
    `Authorization` header. A direct in-process call with no header gets
    `admin:<identifier>`, i.e. `admin:admin` for the break-glass identity.
    """
    if not identity:
        return "anonymous"
    if identity.get("role") != "admin":
        return "account"
    if is_break_glass(bearer_of(authorization)):
        return "admin:@token"
    return f"admin:{identity.get('identifier') or 'admin'}"


def client_host(request) -> str | None:
    """The address a throttle counts a caller under (S15): `request.client.host`
    as uvicorn reports it. Never parsed from `X-Forwarded-For` here: a client
    that can set the header would pick its own key per request. Behind nginx
    this is nginx's address until uvicorn trusts the proxy (B12)."""
    client = getattr(request, "client", None) if request is not None else None
    return client.host if client else None


def require_user(identity: Annotated[dict, Depends(require_auth)]) -> dict:
    """A user account (token or password session), never the admin: the admin
    identity has no `profiles` row, so a write keyed on its profile_id would
    break a foreign key (B5 spec §13.4). 403, not 401: the credential is fine."""
    if identity["role"] == "admin":
        raise HTTPException(403, "This is for user accounts, not the admin.")
    return identity


def stream_token_query_allowed() -> bool:
    """`config.STREAM_ALLOW_TOKEN_QUERY` (B6 §2). True until the frontend opens
    streams with tickets, then the owner flips it off; read through getattr so
    the backend works before the Pipeline Infra lane adds the flag (DEC-242)."""
    import config
    return bool(getattr(config, "STREAM_ALLOW_TOKEN_QUERY", True))


def identity_from_query_token(token: str | None) -> dict:
    """SSE only, and only while `stream_token_query_allowed()`: the old way,
    the account's credential as ?token=. Being retired by stream tickets (B6)
    because every access log on the way writes the URL. Deliberately confined
    to the events route; every other route uses the Authorization header.
    """
    return _identity_or_401(token)


Identity = Annotated[dict, Depends(require_auth)]
UserIdentity = Annotated[dict, Depends(require_user)]
AdminIdentity = Annotated[dict, Depends(require_admin)]
Caller = Annotated[Scope, Depends(require_scope)]
