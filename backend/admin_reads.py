"""
Admin reads of other accounts' data, recorded before the data is sent
(owner decision 2026-12-16, `backend/owner_decisions.md` C8; DEC-400).

`routes/admin.py` always did this for its two vault routes. The ordinary
routes (runs, Build-Profile entries, search, the log plane) let an admin see
everyone's data through `registry.owns` / `visible_entries` with no trail.
They now come through here, so there is one rule:

- the line is `admin_data_access`, about the account whose data it is, so that
  account sees it in `/logs/mine` (never which admin);
- it is written BEFORE the answer is sent, and if it cannot be written the
  answer is refused with a 503 and no data;
- an admin's own data needs no line. Every admin shares one profile_id, so
  "own" covers what another admin started too.

`record` is for opening one thing (a run): every open is a line.
`record_once` is for lists a screen re-reads by itself: one line per admin,
account and resource per REPEAT_SECONDS.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable

from fastapi import HTTPException

from backend import logplane
from backend.deps import audit_actor

NOT_RECORDED = "Could not record the access audit entry; refusing access"
REPEAT_SECONDS = 600

# (actor, owner, resource) -> when its last line was written. In memory, so a
# restart may write one line early; never one too few.
_recorded: dict[tuple[str, str | None, str], float] = {}
_recorded_lock = threading.Lock()


def write_access(actor: str, owner: str | None, resource: str, run_id: str | None = None) -> None:
    """One `admin_data_access` line, or a 503. `owner` None: the data names no
    single account (a list across accounts, or a record from before ownership)."""
    try:
        logplane.write("audit", event="admin_data_access", actor=actor, profile_id=owner,
                       run_id=run_id, fields={"resource": resource}, critical=True)
    except Exception as exc:
        raise HTTPException(503, NOT_RECORDED) from exc


def _others(identity: dict, owners: Iterable[str | None]) -> list[str | None]:
    """The accounts in `owners` this caller is reading as an admin, each once.
    Empty for a user: `owns` and `visible_entries` only ever give them their own."""
    if identity.get("role") != "admin":
        return []
    return [o for o in dict.fromkeys(owners) if o is None or o != identity.get("profile_id")]


def record(identity: dict, authorization: str | None, owner: str | None, resource: str,
           run_id: str | None = None) -> None:
    """An admin opens one thing of another account's."""
    for other in _others(identity, [owner]):
        write_access(audit_actor(identity, authorization), other, resource, run_id)


def _due(key: tuple[str, str | None, str]) -> bool:
    with _recorded_lock:
        last = _recorded.get(key)
    return last is None or time.monotonic() - last >= REPEAT_SECONDS


def _stamp(key: tuple[str, str | None, str]) -> None:
    now = time.monotonic()
    with _recorded_lock:
        _recorded[key] = now
        if len(_recorded) > 10_000:   # drop expired entries now and then
            for k in [k for k, t in _recorded.items() if now - t >= REPEAT_SECONDS]:
                _recorded.pop(k, None)


def record_once(identity: dict, authorization: str | None, owners: Iterable[str | None],
                resource: str) -> None:
    """An admin reads a list holding these accounts' data. The time is stamped
    only after the line is on disk, so a failed write is tried again on the next
    read."""
    others = _others(identity, owners)
    if not others:
        return
    actor = audit_actor(identity, authorization)
    for other in others:
        key = (actor, other, resource)
        if not _due(key):
            continue
        write_access(actor, other, resource)
        _stamp(key)
