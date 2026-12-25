"""
The log plane, read-only (backend/bugs.md "2026-10-09 (design)" §5).

`/logs/mine` is every authenticated caller's own, server-projected view —
`backend/logplane.for_user()` strips every field with no allowlisted entry
for that event type before this route ever sees it, so there is nothing left
here to accidentally leak by passing the wrong thing through. `/admin/logs`
is unprojected and admin-only (403, never 401, for anyone else — the same
discipline as every other admin route in this package).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException

from backend import admin_reads, logplane
from backend.deps import AdminIdentity, Caller

router = APIRouter()


def _checked_kind(kind: str | None) -> str | None:
    """`kind` validated at the boundary, or 400 (bugs_audit_fixed.md #68 item 3).

    `logplane._path()` raises `ValueError` on an unknown kind, which escaped
    both routes uncaught as a **500** for what is plainly a bad query param.
    400 rather than an empty result: "no such kind" and "you have no entries
    of that kind" are different answers, and silently returning the second
    for the first hides a client's typo. 400 rather than 404 because the
    route exists and it is the argument that doesn't, and never 401/403 —
    `deps.py`'s discipline reserves those, and a 401 would sign the caller
    out over a typo.

    Validated here, not as a FastAPI `Literal` on the signature: these two
    functions are also called directly (by tests, and anything in-process),
    where annotations do no validating at all, so the guard has to be in the
    body to actually hold.
    """
    if kind is not None and kind not in logplane.KINDS:
        raise HTTPException(400, f"Unknown log kind {kind!r}. "
                                 f"Expected one of: {', '.join(logplane.KINDS)}.")
    return kind


@router.get("/logs/mine")
def logs_mine(scope: Caller, kind: str | None = None, run_id: str | None = None,
              since: str | None = None, cursor: str | None = None, limit: int = 100):
    return logplane.for_user(scope.profile_id, kind=_checked_kind(kind), run_id=run_id,
                              since=since, cursor=cursor, limit=limit)


MAX_EVENTS = 10


def _checked_events(events: str | None) -> list[str] | None:
    """`events=a,b,c` (B7, A26): at most MAX_EVENTS names, blanks dropped. More
    is a 400, like an unknown kind, never a silently shortened filter."""
    if events is None:
        return None
    names = [e.strip() for e in events.split(",") if e.strip()]
    if len(names) > MAX_EVENTS:
        raise HTTPException(400, f"At most {MAX_EVENTS} event names at once.")
    return names or None


@router.get("/admin/logs")
def admin_logs(identity: AdminIdentity, kind: str | None = None, profile_id: str | None = None,
                run_id: str | None = None, event: str | None = None, since: str | None = None,
                cursor: str | None = None, limit: int = 100, actor: str | None = None,
                until: str | None = None, events: str | None = None,
                authorization: Annotated[str | None, Header()] = None):
    """Unprojected, admin-only. B7 (A26) adds `actor` (`admin` also matches
    every `admin:<name>`; anything else is exact: `cli`, `account`,
    `anonymous`, `admin:@token`), `until` (exclusive) and `events` (comma
    list). `profile_id` is the account filter. Old `account` lines carry no
    name in the actor; filter those by `profile_id`.

    Reading it is recorded, or refused with a 503 (DEC-400): narrowed to an
    account or a run, one line per account in the page; unnarrowed, one line
    naming nobody. With a full disk this view is closed too: the reason is then
    in the server's own output."""
    result = logplane.query(_checked_kind(kind), profile_id=profile_id, run_id=run_id,
                           event=event, since=since, cursor=cursor, limit=limit,
                           actor=actor, until=until, events=_checked_events(events))
    narrowed = profile_id is not None or run_id is not None
    admin_reads.record_once(identity, authorization,
                            [e.get("profile_id") for e in result["entries"]] if narrowed else [None],
                            "logs")
    return result
