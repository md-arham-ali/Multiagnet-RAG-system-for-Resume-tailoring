"""
How many demo runs one account may start: `STARTS_PER_HOUR` in any 60 minutes
(owner decision 2026-12-24, `context/owner_decisions.md` C21; DEC-409).

Demo runs are free (DEC-299), so the run allowance does not limit them, yet each
one uses server CPU and disk. Keyed on the account, not the token: a reissued
token must not start a fresh count. Only starts that worked are counted, so a
refused or failed start never makes the wait longer.

In memory, per process, like `backend/auth/tickets.py`: assumes one uvicorn
worker, and a restart clears the counts. The caller holds the account's
`registry.owner_lock` from `wait_seconds` to `record`, so two starts of one
account cannot both take the last place.
"""

from __future__ import annotations

import threading
import time
from collections import deque

STARTS_PER_HOUR = 20
WINDOW_S = 3600

_lock = threading.Lock()
# profile_id -> times of its demo starts inside the window, oldest first
_starts: dict[str, deque] = {}


def wait_seconds(profile_id: str) -> int:
    """0 if this account may start a demo run now, else whole seconds (>= 1)
    until it may. Counts nothing."""
    now = time.monotonic()
    with _lock:
        _prune(now)
        times = _starts.get(profile_id)
        if times is None or len(times) < STARTS_PER_HOUR:
            return 0
        return max(1, int(times[0] + WINDOW_S - now) + 1)


def record(profile_id: str) -> None:
    """Count one demo run that has started."""
    now = time.monotonic()
    with _lock:
        _prune(now)
        _starts.setdefault(profile_id, deque()).append(now)


def reset() -> None:
    """Forget every count (tests)."""
    with _lock:
        _starts.clear()


def _prune(now: float) -> None:
    for key in list(_starts):
        times = _starts[key]
        while times and times[0] <= now - WINDOW_S:
            times.popleft()
        if not times:
            del _starts[key]
