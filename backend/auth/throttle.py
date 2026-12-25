"""
Sign-in throttle: in-memory, per process, no FastAPI import. Built for
`/admin/login` (closes the B4 deploy hold, `bugs_audit_fixed.md` #126.1); since
batch B5 it also guards `/user/login` and `/user/password` (per name, same as
admin) and, per address only, `/user/register`, `/auth/request-access` and
`/auth/login` (spec "2026-11-19 (B5 spec)" §5 as amended by §13.8-11).

A door with no name to count (`by_name=False`) has only check 1 below: no
shared "empty name" key whose reservation nobody ever gives back, which would
otherwise make every caller of an open form wait (review before B5).

Assumption: exactly one uvicorn worker. A restart clears every counter.

Two checks, both BEFORE the caller runs its password KDF, so a refused attempt
costs no hash and says nothing about whether the name exists:

1. **Per address**: a sliding window of attempts per door (60 s for the
   login doors, 1 h for sign-up and request-access). Over the cap -> 429.
2. **Per name**: failures are counted for unknown names too.
   - `THROTTLE_TRUST_IP` off (today: behind nginx every client has nginx's
     address, so "per (name, ip)" would really be "per name"): a progressive
     delay keyed on the name alone. After n failures the next attempt waits
     min(60, 2^(n-1)) s. Known limit (B5 review): a client that keeps one
     wrong guess a minute going and polls for the opening slot can keep a
     name at that 60 s wait for as long as it keeps at it, because a refused
     poll costs it nothing. No clean fix while every client shares nginx's
     address; the hard lock (below) replaces this once the address is real.
   - `THROTTLE_TRUST_IP` on (set together with uvicorn's
     `--forwarded-allow-ips`, B12): a hard lock keyed (name, ip): 5 failures
     inside 15 min lock that pair for 15 min.

An attempt is reserved (counted as a failure) when it is let through, and
`succeeded()` takes the reservation back. Counting only after the KDF would let
N parallel guesses all pass the check before the first failure was recorded
(same lesson as `/admin/password`, DEC-222).

Names are kept only as a SHA-256 digest: a password typed into the username
box would otherwise sit in memory for 15 minutes.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass

import config

WINDOW_S = 15 * 60          # how long a name's failures are remembered
IP_WINDOW_S = 60            # the per-address sliding window
HARD_LOCK_FAILURES = 5      # trusted-ip mode: failures before the 15 min lock
MAX_DELAY_S = 60            # blind-ip mode: the longest wait one name can impose
MAX_KEYS = 10_000           # per table; never makes a legitimate attempt fail
_PRUNE_EVERY = 256          # calls between sweeps of stale keys
_NAME_CHARS = 256           # longer input is cut before hashing


def trust_ip() -> bool:
    """`config.THROTTLE_TRUST_IP`, false until the Pipeline Infra lane adds it
    and the deploy forwards real client addresses (asked in backend/bugs.md)."""
    return bool(getattr(config, "THROTTLE_TRUST_IP", False))


def ip_key(host: str | None) -> str:
    """The address a client is counted under. IPv6 is keyed on its /64: one
    host usually owns the whole /64 and could rotate through it for free."""
    if not host:
        return "unknown"
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host[:64]
    if addr.version == 6 and addr.ipv4_mapped is None:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    # IPv4Address has no `ipv4_mapped` (bugs_audit_fixed.md #148).
    return str(getattr(addr, "ipv4_mapped", None) or addr)


def name_key(name: str | None) -> str:
    """A digest of the loosely normalised name. Looser than
    `admins.normalise_username` on purpose: a name that rule refuses must
    still be counted, or it would be a free guess.

    Whitespace is collapsed BEFORE the length cut (B5 review): cutting first
    let " "*254 + "alice", " "*255 + "alice", ... each reach the account
    "alice" (the lookup strips and collapses the whole string) under its own
    key, one fresh delay ladder per padding length."""
    text = " ".join(unicodedata.normalize("NFKC", name or "").split())[:_NAME_CHARS]
    text = " ".join(text.casefold().split())
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _delay(failures: int) -> float:
    return 0.0 if failures <= 0 else float(min(MAX_DELAY_S, 2 ** (failures - 1)))


@dataclass
class Decision:
    allowed: bool
    retry_after: int = 0        # whole seconds, >= 1 when refused
    ticket: tuple | None = None  # (key, trusted, previous last, reserved at); None if untracked
    audit: dict | None = None    # set on the FIRST refusal per key per window


class Throttle:
    def __init__(self, route: str, ip_per_min_blind: int, ip_per_min_trusted: int,
                 ip_window_s: int = IP_WINDOW_S, by_name: bool = True):
        """`ip_per_min_*` are attempts per `ip_window_s` (60 s unless given:
        the sign-up doors count per hour). `by_name=False`: address cap only."""
        self.route = route
        self._ip_cap = (ip_per_min_blind, ip_per_min_trusted)
        self._ip_window = ip_window_s
        self._by_name = by_name
        self._lock = threading.Lock()
        # name key -> {"count", "last", "noted"}; oldest first (move_to_end on use)
        self._names: OrderedDict[tuple, dict] = OrderedDict()
        # ip key -> {"hits": deque[float], "noted": float}
        self._ips: OrderedDict[str, dict] = OrderedDict()
        self._calls = 0

    # -- public -------------------------------------------------------------

    def begin(self, name: str | None, host: str | None) -> Decision:
        """Check and, if allowed, reserve one attempt. The caller must call
        `succeeded(decision.ticket)` on a correct password; a failure needs no
        call (the reservation already counts it)."""
        trusted = trust_ip()
        ip = ip_key(host)
        # Outside the lock: NFKC of a long string is the slow part, and every
        # caller of this door would otherwise wait behind it.
        name_digest = name_key(name) if self._by_name else None
        now = time.monotonic()
        with self._lock:
            self._calls += 1
            if self._calls % _PRUNE_EVERY == 0:
                self._prune(now)

            # 1. per address
            rec = self._ips.get(ip)
            if rec is not None:
                hits = rec["hits"]
                while hits and hits[0] <= now - self._ip_window:
                    hits.popleft()
                cap = self._ip_cap[1 if trusted else 0]
                if len(hits) >= cap:
                    retry = hits[0] + self._ip_window - now
                    audit = None
                    if rec["noted"] <= now - self._ip_window:
                        rec["noted"] = now
                        audit = {"route": self.route, "by": "ip", "count": len(hits)}
                    return Decision(False, _secs(retry), audit=audit)

            if not self._by_name:
                if rec is None:
                    rec = self._insert(self._ips, ip, {"hits": deque(), "noted": -math.inf}, now)
                rec["hits"].append(now)
                self._ips.move_to_end(ip)
                return Decision(True)

            # 2. per name (or per (name, ip) once the address is real)
            key = (name_digest, ip) if trusted else (name_digest,)
            entry = self._names.get(key)
            if entry is not None and now - entry["last"] > WINDOW_S:
                entry = None
                self._names.pop(key, None)
            if entry is not None:
                if trusted:
                    retry = (entry["last"] + WINDOW_S - now
                             if entry["count"] >= HARD_LOCK_FAILURES else 0)
                else:
                    retry = entry["last"] + _delay(entry["count"]) - now
                if retry > 0:
                    audit = None
                    # A timestamp, not a bool: one line per key per WINDOW_S
                    # even while a long attack keeps the entry alive (§13.11).
                    if entry["noted"] <= now - WINDOW_S:
                        entry["noted"] = now
                        audit = {"route": self.route, "by": "name", "count": entry["count"]}
                    return Decision(False, _secs(retry), audit=audit)

            # 3. allowed: reserve the attempt on both tables
            if rec is None:
                rec = self._insert(self._ips, ip, {"hits": deque(), "noted": -math.inf}, now)
            if rec is not None:
                rec["hits"].append(now)
                self._ips.move_to_end(ip)
            previous = entry["last"] if entry is not None else None
            if entry is None:
                entry = self._insert(self._names, key,
                                     {"count": 0, "last": now, "noted": -math.inf}, now)
            if entry is None:   # table full of live locks: let it through, untracked
                return Decision(True)
            entry["count"] += 1
            entry["last"] = now
            self._names.move_to_end(key)
            return Decision(True, ticket=(key, trusted, previous, now))

    def succeeded(self, ticket: tuple | None) -> None:
        """The password was right. Trusted-ip mode clears this (name, ip) pair.
        Blind mode only takes back this attempt's reservation: the name's
        earlier failures may be someone else's guesses, and wiping them on the
        real owner's sign-in would hand the guesser a fresh 1 s delay (§13.10)."""
        if ticket is None:
            return
        key, trusted, previous, reserved_at = ticket
        if trusted:
            with self._lock:
                self._names.pop(key, None)
            return
        self.release(ticket)

    def release(self, ticket: tuple | None) -> None:
        """Hand back ONE reservation, in either mode: the attempt made no guess
        (a session already at its wrong-guess limit). Unlike a trusted-mode
        `succeeded()`, it never wipes the pair's earlier failures.

        Takes back the count and, only if no later attempt has reserved since,
        the timestamp: a right password must neither clear the earlier delay
        nor restart it against the owner's very next request, and must not
        erase the timestamp of an attacker's guess that came in meanwhile."""
        if ticket is None:
            return
        key, _trusted, previous, reserved_at = ticket
        with self._lock:
            entry = self._names.get(key)
            if entry is None:
                return
            entry["count"] = max(0, entry["count"] - 1)
            if previous is not None and entry["last"] == reserved_at:
                entry["last"] = previous

    def reset(self) -> None:
        """Forget everything (tests)."""
        with self._lock:
            self._names.clear()
            self._ips.clear()
            self._calls = 0

    # -- internal -----------------------------------------------------------

    def _blocking(self, table: OrderedDict, value: dict, now: float) -> bool:
        if table is self._ips:
            return False
        if now - value["last"] > WINDOW_S:
            return False
        # Either mode's block counts: a key must not be evicted out of a lock.
        if value["count"] >= HARD_LOCK_FAILURES:
            return True
        return value["last"] + _delay(value["count"]) > now

    def _insert(self, table: OrderedDict, key, value: dict, now: float) -> dict | None:
        """Add a key, evicting the oldest key that is not holding anyone back.
        Returns None (do not track) only if every key is a live lock: the
        ceiling must never be what refuses a legitimate attempt."""
        if len(table) >= MAX_KEYS:
            for old, old_value in table.items():
                if not self._blocking(table, old_value, now):
                    del table[old]
                    break
            else:
                return None
        table[key] = value
        return value

    def _prune(self, now: float) -> None:
        for key in [k for k, v in self._names.items() if now - v["last"] > WINDOW_S]:
            del self._names[key]
        for key in [k for k, v in self._ips.items()
                    if not v["hits"] or v["hits"][-1] <= now - self._ip_window]:
            del self._ips[key]


def _secs(seconds: float) -> int:
    return max(1, math.ceil(seconds))


# The admin door. Admins are few and sign in rarely, so its per-address cap is
# low in both modes: with the address blind it is in effect a global cap, which
# bounds the door's KDF cost to about 0.3 CPU-seconds per second (DEC-231). A
# flood can make password sign-in wait; the break-glass ADMIN_TOKEN and the CLI
# never pass through here.
ADMIN_LOGIN = Throttle("admin_login", ip_per_min_blind=60, ip_per_min_trusted=30)

# B5 doors (spec §13.8 numbers). Until THROTTLE_TRUST_IP is on, every client
# shares nginx's address, so the blind caps are loose: they bound CPU and disk,
# not one person. The per-name delay on USER_LOGIN is what slows a guesser.
# `/user/password` counts a wrong current password against USER_LOGIN's name
# counter (same key as the login form), so a stolen session is no free oracle.
USER_LOGIN = Throttle("user_login", ip_per_min_blind=300, ip_per_min_trusted=30)
# Sign-up and the token-only request form: per address per HOUR. No name key:
# a sign-up guesses nothing, and a per-name key would let anyone block a name.
USER_REGISTER = Throttle("user_register", ip_per_min_blind=100, ip_per_min_trusted=5,
                         ip_window_s=3600, by_name=False)
REQUEST_ACCESS = Throttle("request_access", ip_per_min_blind=100, ip_per_min_trusted=5,
                          ip_window_s=3600, by_name=False)
# Paste-a-token sign-in. A 256-bit token cannot be guessed, so this only bounds
# load; it counts every attempt per address.
TOKEN_LOGIN = Throttle("token_login", ip_per_min_blind=300, ip_per_min_trusted=30, by_name=False)
# A token holder setting a FIRST password (/user/password without a session):
# one KDF per call and nothing guessed, so an address cap bounds the CPU (§13.12).
PASSWORD_SET = Throttle("user_password_set", ip_per_min_blind=30, ip_per_min_trusted=10,
                        by_name=False)

ALL = (ADMIN_LOGIN, USER_LOGIN, USER_REGISTER, REQUEST_ACCESS, TOKEN_LOGIN, PASSWORD_SET)


def reset_all() -> None:
    """Forget every door's counters (tests: the instances live for the whole
    process, so a suite that signs in many times would otherwise trip them)."""
    for door in ALL:
        door.reset()
