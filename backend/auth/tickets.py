"""
Stream tickets (batch B6, `backend/bugs.md` "2026-11-19 (B6 spec)" §2 + §10.4).

`EventSource` cannot set headers, so the run stream used to take the account's
long-lived credential in `?token=`, and every access log on the way wrote it to
disk. A ticket replaces it in the URL: minted over `Authorization: Bearer`,
good for ONE stream open of ONE run, within 60 s.

In memory, no FastAPI import. Assumes one uvicorn worker (as `throttle.py`); a
restart clears every ticket and the client simply mints again.

Only the ticket's SHA-256 is a key. The minting credential IS held raw, in
memory, for the ticket's 60 s: the stream must re-check it every 15 s for as
long as it stays open (DEC-220), and only the raw value resolves. It is never
logged and never leaves this process.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict, deque

from backend.auth.crypto import hash_secret

TTL_S = 60
PER_CREDENTIAL = 20      # outstanding tickets per credential; oldest evicted
MINTS_PER_MIN = 30       # per credential, sliding 60 s window
MAX_TICKETS = 5_000      # hard ceiling across everyone; oldest evicted
PREFIX = "st_"

_lock = threading.Lock()
# ticket hash -> {"run_id", "credential", "cred_key", "expires"}; oldest first
_tickets: OrderedDict[str, dict] = OrderedDict()
# credential hash -> deque of mint times (rate window)
_mints: dict[str, deque] = {}


class TooMany(Exception):
    """This credential minted more than MINTS_PER_MIN in the last minute."""

    def __init__(self, retry_after: int):
        super().__init__("Too many stream tickets")
        self.retry_after = retry_after


def mint(credential: str, run_id: str) -> tuple[str, int]:
    """A new single-use ticket for `run_id`, bound to `credential` (the raw
    bearer value the caller authenticated with). The caller must already have
    checked that this credential owns the run. Raises TooMany over the rate."""
    raw = PREFIX + secrets.token_urlsafe(24)
    cred_key = hash_secret(credential)
    now = time.monotonic()
    with _lock:
        _prune(now)
        hits = _mints.setdefault(cred_key, deque())
        while hits and hits[0] <= now - 60:
            hits.popleft()
        if len(hits) >= MINTS_PER_MIN:
            raise TooMany(max(1, int(hits[0] + 60 - now) + 1))
        hits.append(now)
        mine = [k for k, v in _tickets.items() if v["cred_key"] == cred_key]
        for k in mine[: max(0, len(mine) - PER_CREDENTIAL + 1)]:
            del _tickets[k]
        while len(_tickets) >= MAX_TICKETS:
            _tickets.popitem(last=False)
        _tickets[hash_secret(raw)] = {"run_id": run_id, "credential": credential,
                                      "cred_key": cred_key, "expires": now + TTL_S}
    return raw, TTL_S


def redeem(raw: str | None, run_id: str) -> str | None:
    """The credential a ticket was minted with, or None for an unknown, used,
    expired or other-run ticket. Single use: a matching ticket is removed on
    ANY redeem, even one for the wrong run, so a leaked ticket cannot be
    retried against the right one. The caller must re-resolve the returned
    credential (a token revoked or a session ended inside the 60 s must not
    open a stream, §10.4)."""
    if not raw or not raw.startswith(PREFIX):
        return None
    now = time.monotonic()
    with _lock:
        entry = _tickets.pop(hash_secret(raw), None)
    if entry is None or entry["expires"] <= now or entry["run_id"] != run_id:
        return None
    return entry["credential"]


def reset() -> None:
    """Forget every ticket (tests)."""
    with _lock:
        _tickets.clear()
        _mints.clear()


def _prune(now: float) -> None:
    for k in [k for k, v in _tickets.items() if v["expires"] <= now]:
        del _tickets[k]
    for k in [k for k, d in _mints.items() if not d or d[-1] <= now - 60]:
        del _mints[k]
