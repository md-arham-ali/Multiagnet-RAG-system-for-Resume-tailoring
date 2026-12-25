"""
Run records, per-owner run slots, and ownership.

The bridge used to hold ONE `_active_run` for the whole process, so any new run
superseded whichever run happened to be in flight — regardless of who started
it. With real identities that is wrong: one user's run must never abort
another's. Runs are now slotted per owner (`profile_id`).

`profile_id`, not `token_id` (backend/bugs.md "2026-10-09 (design)" §1,
built 2026-10-10): a re-issued token is a new `token_id` for the same
account, and keying ownership off it would silently orphan that account's
own in-flight runs and run history the moment its token is replaced.
`token_id` still rides on every run record, but only for audit — never for
an `owns()`/`_active` lookup.

Ownership failures are 403, never 404 or 401 — see backend/deps.py for why.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import PurePosixPath

import config
from backend.auth.store import ADMIN_TOKEN_ID
from backend.auth import user_accounts
from backend.deps import ScopeError, contained_path
from backend.jsonstore import read_json, update_json, write_json
from backend.runs.worker import (emit_gate_wait, final_accepted_in, gate_info, pending_interrupt,
                                 run_worker, run_worker_finish, run_worker_resume)

log = logging.getLogger("backend")

_LOCK = threading.RLock()
_runs: dict[str, dict] = {}          # run_id -> run record (in-memory, this process)
_active: dict[str, dict] = {}        # owner profile_id -> that owner's in-flight run

# In-memory runs are pruned past this; every run is on disk regardless, so the
# only thing lost is live SSE replay of a long-finished run.
MAX_RETAINED = 50

# Fallback for a resumed run whose log predates save_log() persisting `pace`
# (below). Same default RunRequest.pace_seconds uses.
_DEFAULT_PACE = 0.8

# A log's event trail is parked, not finished, when its last event is this -
# see save_log()'s new call inside worker._park (bugs.md "gate 4" §7). Any
# other type as the last line means the process died mid-stream somewhere
# that was never a gate; resume() will find no pending interrupt for those
# and refuse, same as it would for an unknown thread_id.
_PARKED_LAST_EVENT = "gate_wait"

# Terminal event type -> this run's outcome, for list_for's summary. Before
# this, "completed: any(type == run_done)" collapsed a crash and a
# supersede into the same "false" - the Runs list and Account page showed
# both identically, in red, as "stopped" (bugs.md "2026-10-08" §5 /
# "Round 8-10" §7: "an errored run is indistinguishable from a cancelled
# one"). None for a run still in progress, including one merely parked at
# an open gate - that's `interrupted` above, not an outcome.
_OUTCOME = {"run_done": "done", "run_error": "error", "run_stopped": "stopped"}


def ending(run: dict) -> bool:
    """Its last step is over: it is being saved, or has ended. Read under the
    run's lock."""
    events = run.get("events") or []
    return bool(run.get("done") or run.get("closing")
                or (events and _OUTCOME.get(events[-1].get("type"))))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log_path(run_id: str):
    # run_id is server-generated (uuid4().hex[:8]) at every call site that
    # writes - save_log() below only ever receives its own run["id"]. It is
    # NOT trusted here: load_log() is also reached with run_id straight off
    # the URL (GET /runs/{id}/log, /document), so the containment check has
    # to live where the untrusted value actually enters, not rely on every
    # future caller remembering to pre-validate it.
    return config.RUNS_DIR / f"{run_id}.json"


def save_log(run: dict) -> None:
    """Persist the run's event trail. Atomic — a crash mid-write kept the old
    file intact rather than truncating the audit trail (it used to be a bare
    write_text).

    Called from inside a gate now, not only at the end (worker._persist, for
    "gate 4" §7's restart survival) - `pace` is included so a run resumed
    from one of those mid-run writes keeps its original presentation pacing
    instead of silently falling back to _DEFAULT_PACE. Read with .get(), not
    the hard `run[k]` every other field here uses: unlike those, "pace" is
    allowed to be absent on a run dict a caller built by hand (tests do),
    since resume() already tolerates a log that predates this field.
    """
    data = {k: run[k] for k in
            ("id", "job_description", "mode", "started", "owner", "token_id", "cv", "sample_cv", "events")}
    data["pace"] = run.get("pace", _DEFAULT_PACE)
    # Kept with the run (#144.B1), so a retry after a restart finds it: seen()
    # falls back to the logs when its in-memory table has forgotten.
    if run.get("client_request_id"):
        data["client_request_id"] = run["client_request_id"]
    write_json(_log_path(run["id"]), data)


def load_log(run_id: str) -> dict | None:
    """None for an unknown run_id - including a crafted one, and a damaged one.

    Before this, a run_id like "../../../etc/passwd" resolved straight
    through to config.RUNS_DIR/"../../../etc/passwd.json", outside RUNS_DIR
    entirely (backend/bugs.md "2026-10-09 (design)" §2: "a crafted run_id or
    cv_id cannot climb out" - confirmed exploitable before this fix, not
    hypothetical). An admin caller's `owns()` check passes regardless of a
    record's content, so this was a real arbitrary-*.json-read for that
    role, not just for the run's own owner. contained_path() raising is
    treated the same as "file not found" - the two are indistinguishable to
    a caller either way.

    A file that is not a readable JSON **object** reads as unknown too
    (bugs_audit_fixed.md #68 item 6). `read_json` turns an empty or
    whitespace-only file into its `default` - which is `[]`, not None, since
    `default is None` means "a new list" there - and a truncated one raises
    `JSONDecodeError`. Both used to reach `owns()`, where an admin passes the
    role check and `[].get(...)` is an `AttributeError`, and the raise was
    never caught either: a **500** on `/runs/{id}/log` and `/document` for a
    damaged file, not for a bad request. `list_for()` already skipped both,
    so two readers of the same file disagreed about whether it existed.

    "Unknown" rather than a 5xx: the caller can do nothing about a
    half-written file, and a 404 says exactly what the admin's own Runs list
    already says about it. Logged rather than silent, so the file stays
    findable by whoever can repair or delete it.
    """
    try:
        path = contained_path(config.RUNS_DIR, f"{run_id}.json")
    except ScopeError:
        return None
    if not path.exists():
        return None
    try:
        data = read_json(path, default=None)
    except (ValueError, OSError) as exc:   # JSONDecodeError/UnicodeDecodeError are ValueErrors
        log.warning("run log %s is unreadable (%s); treating it as unknown",
                    path.name, type(exc).__name__)
        return None
    if not isinstance(data, dict):
        log.warning("run log %s holds %s, not a JSON object; treating it as unknown",
                    path.name, type(data).__name__)
        return None
    return data


def owns(record: dict | None, identity: dict) -> bool:
    """Admin sees everything. Otherwise the owner must match.

    Run logs written before ownership existed have no `owner` key: those are
    admin-visible only, rather than crashing or leaking to whoever asks.
    Compares against `profile_id`, not `token_id` — a run started before a
    re-issued token is still this account's run after the reissue.
    """
    if record is None:
        return False
    if identity["role"] == "admin":
        return True
    return record.get("owner") == identity["profile_id"]


def get(run_id: str) -> dict | None:
    return _runs.get(run_id)


# A run's `final` block ({review, export, learning}) lands on run_done when
# the graph ends cleanly, but on run_error too the moment anything after
# gate 4 fails (worker._drive's except calls the same _close()) - a step
# failing after an approved CV must not lose it (bugs.md "gate 4" §2). A
# reader that only ever checked run_done saw such a run as unreviewed and
# unsaved (backend/bugs.md "2026-10-14 (frontend, Rounds 27-42)" A1) even
# though the file was sitting on disk the whole time.
_TERMINAL_WITH_FINAL = ("run_done", "run_error")


def _find_final_event(events: list[dict]) -> dict | None:
    """The run_done or run_error event carrying this run's `final` block,
    whichever one actually fired."""
    return next((e for e in reversed(events) if e.get("type") in _TERMINAL_WITH_FINAL), None)


def current_export(record: dict) -> dict:
    """This run's saved-CV export paths (`{"md": ..., "txt": ...}`, relative
    to `OUTPUTS_DIR`), or `{}` if nothing was ever saved. The one place this
    is read from, shared by list_for, delete_document and
    routes/runs.py's download_document - a second, independently
    maintained copy of this lookup is exactly how A1 (above) happened in
    the first place: one reader fixed, two others still only checking
    run_done."""
    done = _find_final_event(record.get("events", []))
    return ((done or {}).get("final") or {}).get("export") or {}


def _strip_export(events: list[dict]) -> bool:
    """Null out the export on whichever terminal event carries it, in
    place. True if there was one to strip (the caller only wants to write
    when something actually changed)."""
    done = _find_final_event(events)
    if done is None or not (done.get("final") or {}).get("export"):
        return False
    final = {**done.get("final", {}), "export": None, "export_deleted_at": _now()}
    done["final"] = final
    return True


def delete_document(run_id: str, identity: dict) -> str | None:
    """Delete a run's saved CV (both .md and .txt) and null out the export on
    its run_done event - in memory (if a record is still live) and on disk.

    Design: backend/bugs.md "gate 4" §5c. Raises KeyError (unknown run),
    PermissionError (not the caller's), or RuntimeError (nothing saved to
    delete) - routes/runs.py maps these to 404/403/404.

    Returns the run's `owner` (None for a log predating ownership) so the
    caller can audit the deletion against the account whose document it was
    rather than whoever asked - an admin may delete anyone's (bugs_audit_fixed.md
    #68 item 4). Returned rather than re-looked-up in the route: the record is
    already in hand here, and a second read could disagree with the one the
    ownership check actually passed.
    """
    record = get(run_id) or load_log(run_id)
    if record is None:
        raise KeyError("Unknown run")
    if not owns(record, identity):
        raise PermissionError("Not your run")

    export = current_export(record)
    if not export:
        raise RuntimeError("No saved document for this run")

    for rel in export.values():
        try:
            path = contained_path(config.OUTPUTS_DIR, rel)
        except ScopeError:
            continue  # already not a real file under OUTPUTS_DIR - nothing to unlink
        path.unlink(missing_ok=True)

    live = get(run_id)
    if live is not None:
        _strip_export(live.get("events", []))

    def _clear(data):
        if not data or not _strip_export(data.get("events", [])):
            return None, None  # no write: nothing on disk to change
        return data, None

    update_json(_log_path(run_id), _clear, default=None)
    return record.get("owner")


def abort(run: dict) -> None:
    """Unblock a run parked on a gate so its worker thread can exit.

    Its own flag, not a fake "reject" answer: since the graph owns gating a
    reject no longer ends a run, it sends the work back to the agent that
    produced the artifact (bugs.md #10), so answering one would keep the
    superseded run alive instead of retiring it.
    """
    run["aborted"] = True
    run["gate_event"].set()


def _run_lock(run: dict):
    """The run's own lock (answer_gate's), or a no-op for a hand-built record.
    stop() and start() abort under it, so an abort and an accepted final
    review are ordered (#145.2)."""
    return run.get("lock") or nullcontext()


def _prune() -> None:
    finished = [r for r in _runs.values() if r.get("done")]
    for stale in sorted(finished, key=lambda r: r["started"])[: max(0, len(finished) - MAX_RETAINED)]:
        _runs.pop(stale["id"], None)


# start() itself reads _active[owner], releases _LOCK, aborts + joins the old
# run, then re-takes _LOCK to install the new one. Two concurrent starts from
# ONE owner can both read the same "previous" run and both proceed: the
# second overwrites _active[owner], so the first is never aborted - it keeps
# running, parked at its first gate forever, still holding a worker thread and
# a sqlite connection, and in live mode still spending quota (bugs.md
# 2026-10-09 "Round 8-10" #4b - "a real bug, not a UX nicety"). owner_lock
# serialises start() per owner, which closes that window; other owners are
# never blocked by it.
_OWNER_LOCKS_GUARD = threading.Lock()
_owner_locks: dict[str, threading.Lock] = {}


def owner_lock(owner: str) -> threading.Lock:
    """The lock that serialises start() for this one owner, created once."""
    with _OWNER_LOCKS_GUARD:
        lock = _owner_locks.get(owner)
        if lock is None:
            lock = _owner_locks[owner] = threading.Lock()
        return lock


# (owner, client_request_id) -> (run_id, seen_at). Lets a retried POST /runs
# (a network blip, a double-submit before the frontend's in-flight guard
# mounts) get its own run back instead of spending a second allowance -
# bugs.md #4a. Kept only long enough to catch a genuine retry, not as a
# permanent index.
_SEEN_LOCK = threading.Lock()
_SEEN_TTL_SECONDS = 600
_seen: dict[tuple[str, str], tuple[str, float]] = {}


def seen(owner: str, client_request_id: str) -> str | None:
    """The run_id already started for this (owner, client_request_id), if any
    and not yet expired. Falls back to the saved run logs (#144.B1): the
    in-memory table is empty after a restart, and a retry then spent a
    second run."""
    key = (owner, client_request_id)
    with _SEEN_LOCK:
        entry = _seen.get(key)
        if entry is not None:
            run_id, ts = entry
            if time.monotonic() - ts <= _SEEN_TTL_SECONDS:
                return run_id
            _seen.pop(key, None)
            return None
    return _seen_on_disk(owner, client_request_id)


def _seen_on_disk(owner: str, client_request_id: str) -> str | None:
    """A saved run of this owner carrying this request id, started within the
    same TTL. Only logs written within the TTL are opened (file mtime), so a
    long history is not read on every start."""
    cutoff = time.time() - _SEEN_TTL_SECONDS
    if not config.RUNS_DIR.is_dir():
        return None
    for path in config.RUNS_DIR.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        data = load_log(path.stem)
        if (data is None or data.get("owner") != owner
                or data.get("client_request_id") != client_request_id):
            continue
        try:
            started = datetime.fromisoformat(data.get("started") or "").timestamp()
        except (TypeError, ValueError):
            continue
        if started >= cutoff:
            return data.get("id") or path.stem
    return None


def remember(owner: str, client_request_id: str | None, run_id: str) -> None:
    """Record that this request id started run_id, for seen() to find."""
    if not client_request_id:
        return
    now = time.monotonic()
    with _SEEN_LOCK:
        _seen[(owner, client_request_id)] = (run_id, now)
        # Opportunistic prune, so a long-lived process doesn't accumulate one
        # entry per request forever from clients that never retry.
        stale = [k for k, (_, seen_ts) in _seen.items() if now - seen_ts > _SEEN_TTL_SECONDS]
        for k in stale:
            _seen.pop(k, None)


def start(job_description: str, mode: str, pace: float, identity: dict,
          cv_path: str, cv_info: dict | None, sample_cv: bool,
          client_request_id: str | None = None) -> dict:
    """Create + start a run for this owner, superseding only their own.

    cv_path/cv_info/sample_cv come from the caller (backend/routes/runs.py),
    which resolves the owner's current uploaded CV - or, for an admin with
    none, the shared sample (design.md D-CV2) - before any allowance is spent.
    """
    owner = identity["profile_id"]

    with _LOCK:
        previous = _active.get(owner)
    if previous and not previous["done"]:
        with _run_lock(previous):
            # Not past an accepted final review (answer_gate sets that under
            # this same lock): such a run ignores the abort and saves its CV.
            if not previous.get("final_accepted"):
                abort(previous)
        # The wait for the old worker to exit is done by the NEW run's worker
        # thread (worker.run_worker, `after_thread`), not here: joining here
        # held owner_lock for up to 15 s, so the Start request hung and the
        # same account's stop, resume and CV delete waited behind it (#146
        # side effect, DEC-354). A run past an accepted final review ignores
        # the abort and finishes saving its CV (DEC-295); past the 15 s wait
        # the two overlap briefly - separate run ids, checkpoints and files.

    run = {
        "id": uuid.uuid4().hex[:8],
        "job_description": job_description,
        "mode": mode,
        "pace": pace,
        "started": _now(),
        "owner": owner,
        # Audit only - never compare against this for ownership (owns()
        # above compares "owner", which is profile_id).
        "token_id": identity["token_id"],
        "cv_path": cv_path,
        "cv": cv_info,
        "sample_cv": sample_cv,
        "client_request_id": client_request_id,
        # The superseded run's thread, joined by this run's worker before the
        # graph starts (DEC-354). Never persisted.
        "after_thread": (previous.get("thread")
                         if previous and not previous["done"] else None),
        "events": [],
        "gate": None,
        # Serialises answer_gate against itself for this run, so two racing
        # POSTs to one open gate can't both be accepted (bugs.md 2026-10-09
        # "gate 4" #1) - at the final gate that let a reject in one tab
        # silently override an approve in another.
        "lock": threading.Lock(),
        "gate_event": threading.Event(),
        "gate_answer": None,
        "aborted": False,
        "done": False,
    }
    with _LOCK:
        _runs[run["id"]] = run
        _active[owner] = run
        _prune()

    run["thread"] = threading.Thread(
        target=run_worker, args=(run,), kwargs={"on_finish": save_log}, daemon=True
    )
    _start_thread(run)
    return run


def _start_thread(run: dict) -> None:
    """Start the run's worker. If the system refuses a thread, take the run back
    out: nothing would ever end it, and it would hold the account's slot."""
    try:
        run["thread"].start()
    except BaseException:
        with _LOCK:
            _runs.pop(run["id"], None)
            if _active.get(run["owner"]) is run:
                _active.pop(run["owner"], None)
        raise


STOP_REASON = "stopped on request"


def stop(run_id: str, identity: dict) -> dict:
    """End a run on request (DEC-294; Frontend 11-24 ask 8). Never refunds:
    whether a stop gives a run back is the owner's decision (backend
    owner_decisions.md C13), so today a stopped run costs what it cost.

    - A worker still holds it: mark it and abort. A run parked at a gate ends
      at once; one mid-step ends after that step (_drain_stream checks between
      steps), or within a second if the step is only waiting to retry a model
      call (DEC-506). Answers {"status": "stopping"}; the stream shows `run_stopped`.
    - No worker holds it (a restart left it parked, or lost): write
      `run_stopped` to its log, so it is no longer resumable or "interrupted".
      Answers {"status": "stopped"}.
    Raises KeyError (unknown), PermissionError (not the caller's) or
    RuntimeError (already ended, or predates ownership): 404 / 403 / 409.
    Under owner_lock(owner), like start() and resume(), so a stop cannot race
    a resume of the same run.
    """
    with _LOCK:
        live = _runs.get(run_id)
    record = live or load_log(run_id)
    if record is None:
        raise KeyError("Unknown run")
    if not owns(record, identity):
        raise PermissionError("Not your run")
    owner = record.get("owner")
    if owner is None:
        raise RuntimeError("This run predates ownership and cannot be stopped")

    with owner_lock(owner):
        with _LOCK:
            live = _runs.get(run_id)
        if live is not None:
            # Checked and aborted under the run's own lock: answer_gate sets
            # final_accepted under it (#145.2), and the worker saves its final
            # log and sets `done` under it (#145.7).
            with _run_lock(live):
                if not live.get("done"):
                    events = live.get("events") or []
                    if events and _OUTCOME.get(events[-1].get("type")):
                        # The end event is out; the worker is only saving.
                        raise RuntimeError("This run has already ended")
                    if live.get("final_accepted"):
                        # Past an accepted final review: only saving the CV
                        # now, and the worker ignores an abort (DEC-295).
                        raise RuntimeError("This run is saving its approved CV and will finish on its own")
                    if live.get("closing"):
                        # The graph has ended and the result is being saved: a
                        # stop would be answered and then ignored (DEC-425).
                        raise RuntimeError("This run has finished its last step and will end on its own")
                    live["stop_reason"] = STOP_REASON
                    abort(live)
                    return {"status": "stopping", "owner": owner}

        def _end(data):
            if not data:
                return None, "missing"
            events = data.get("events") or []
            if events and _OUTCOME.get(events[-1].get("type")):
                return None, "ended"
            if final_accepted_in(events):
                # Approved, then the process died before saving (#145.3):
                # stopping would drop the CV; Resume finishes it.
                return None, "accepted"
            data["events"] = events + [{"type": "run_stopped", "ts": _now(), "reason": STOP_REASON}]
            return data, "stopped"

        result = update_json(_log_path(run_id), _end, default=None)
        if result == "missing":
            raise KeyError("Unknown run")
        if result == "ended":
            raise RuntimeError("This run has already ended")
        if result == "accepted":
            raise RuntimeError("This run's CV was approved but not saved yet. Resume it to save it")
        return {"status": "stopped", "owner": owner}


def resume(run_id: str, identity: dict) -> dict:
    """Rebuild a run parked at a gate whose process died, and restart its
    worker from exactly that gate.

    Design: backend/bugs.md "gate 4" §7. Never charges a run - a live run
    was already charged when it first started, and a demo run is free
    (DEC-299); this only picks the same run back up. Raises KeyError
    (unknown run), PermissionError (not the caller's), or RuntimeError
    (nothing to resume: a worker already owns this id, another of this
    owner's runs is active, or the run isn't actually parked at a gate) - routes/runs.py maps these to 404/403/409.

    load_log()/owns() run unlocked first (pure reads, same as every other
    route here) so an unknown or not-mine run_id fails fast without ever
    touching a lock. Everything that can actually change in-memory state -
    the "is something already driving this" checks, the graph read, and the
    new run's registration - happens under owner_lock(owner), the same lock
    start() is always called under (routes/runs.py). Without that, a
    resume() racing a concurrent start() for the same owner could read
    _active[owner] as empty, spend the ~20s pending_interrupt() graph read,
    and only then install itself into _active - silently clobbering a run
    that start() had installed there in the meantime, orphaning it exactly
    the way "Round 8-10" #4b already described for two concurrent starts.
    """
    data = load_log(run_id)
    if data is None:
        raise KeyError("Unknown run")
    if not owns(data, identity):
        raise PermissionError("Not your run")

    owner = data.get("owner")
    if owner is None:
        # A log from before per-owner slots existed. Resuming it would have
        # no _active slot to hold it in, and no caller could pass owns()
        # against it going forward either - nothing to attach the resumed
        # run to.
        raise RuntimeError("This run predates ownership and cannot be resumed")

    with owner_lock(owner):
        with _LOCK:
            live = _runs.get(run_id)
            current = _active.get(owner)
        if live is not None and not live.get("done"):
            raise RuntimeError("A worker is already driving this run")
        # A run stopped while no worker held it (registry.stop, DEC-294) still
        # has a pending interrupt in its checkpoint; its log's end event wins.
        # No log any more: the account was deleted while this waited for the lock.
        fresh = load_log(run_id)
        if fresh is None:
            raise KeyError("Unknown run")
        if user_accounts.is_closing(owner):
            raise RuntimeError(user_accounts.CLOSING)
        events = fresh.get("events") or []
        if events and _OUTCOME.get(events[-1].get("type")):
            raise RuntimeError("This run has already ended")
        if current is not None and not current.get("done") and current["id"] != run_id:
            raise RuntimeError("Another run is already active for this owner")

        payload = pending_interrupt(run_id)
        # The final review was accepted, then the process died before run_done
        # (#145.3): no gate is open, but the approved CV is in the checkpoint.
        # Finish the graph and save it instead of refusing.
        finishing = payload is None and final_accepted_in(events)
        if payload is None and not finishing:
            raise RuntimeError("This run is not parked at a gate")
        # Computed and installed before the worker thread exists, let alone
        # runs - so POST .../gate is answerable the instant this call
        # returns, rather than only once that thread gets scheduled and
        # reaches this same computation itself (which, on the first run
        # since a restart, is the ~20s embedding-model cold start). See
        # gate_info's own docstring and _run_loop's `resuming` branch, which
        # is what makes re-deriving it a second time here safe to skip.
        gate = None if finishing else gate_info(payload)

        run = {
            **{k: data.get(k) for k in
               ("id", "job_description", "mode", "started", "owner", "token_id", "cv", "sample_cv",
                "client_request_id")},
            "pace": data.get("pace", _DEFAULT_PACE),
            # From `fresh`, the copy read under the lock.
            "events": list(events),
            "gate": gate,
            "lock": threading.Lock(),
            "gate_event": threading.Event(),
            "gate_answer": None,
            "aborted": False,
            "done": False,
        }
        if finishing:
            run["final_accepted"] = True
        elif events and events[-1].get("type") != _PARKED_LAST_EVENT:
            # The trail ends past this gate (its gate_done was persisted,
            # #143.1) but the graph never took the answer: reopen the review
            # on screen, or the UI would show no form to answer.
            emit_gate_wait(run, gate, payload)
        with _LOCK:
            _runs[run["id"]] = run
            _active[owner] = run
            _prune()

        run["thread"] = threading.Thread(
            target=run_worker_finish if finishing else run_worker_resume,
            args=(run,), kwargs={"on_finish": save_log}, daemon=True
        )
        _start_thread(run)
        return run


def end_all_for(owner: str, wait_seconds: float) -> bool:
    """Stop every run this account has going and wait for the workers to exit.
    False if one is still in its current step: it stays told to stop, so asking
    again later succeeds. A run past an accepted final review is not stopped,
    only waited for: it is saving. The caller has already blocked new starts."""
    with owner_lock(owner):
        going = [r for r in live_for_owner(owner) if not r.get("done")]
        for run in going:
            with _run_lock(run):
                if not run.get("done") and not run.get("final_accepted"):
                    run["stop_reason"] = STOP_REASON
                    abort(run)
    deadline = time.monotonic() + wait_seconds
    for run in going:
        if run.get("thread") is not None:
            run["thread"].join(timeout=max(0.0, deadline - time.monotonic()))
    return all(r.get("done") or not (r.get("thread") and r["thread"].is_alive()) for r in going)


def forget(owner: str) -> None:
    """Drop a deleted account's runs from this process's memory."""
    with _LOCK:
        for run in live_for_owner(owner):
            _runs.pop(run["id"], None)
        _active.pop(owner, None)
    with _SEEN_LOCK:
        for key in [k for k in _seen if k[0] == owner]:
            _seen.pop(key, None)


def live_for_owner(profile_id: str) -> list[dict]:
    """This account's runs held in memory, finished ones included."""
    with _LOCK:
        return [r for r in _runs.values() if r.get("owner") == profile_id]


def unfinished(record: dict) -> bool:
    """A saved log with steps but no end event: parked, lost, or approved and
    not saved yet. All of them can be stopped or resumed from Runs."""
    events = record.get("events") or []
    return bool(events) and _OUTCOME.get(events[-1].get("type")) is None


def cv_ids_in_use(profile_id: str) -> set[str]:
    """Every CV id a run of this account still references: runs held in
    memory (in flight, parked, or finished and not yet pruned) plus every
    saved run log, except runs its text was erased from (DEC-401). Since then
    only a cancelled upload (`pending_only`) asks: `cv_store.delete` keeps
    those files on disk (D2, DEC-253). Call under `owner_lock(profile_id)`, the
    lock `start()` runs under, so a run cannot start on a CV between this
    check and the delete."""
    if not profile_id:
        return set()
    records = live_for_owner(profile_id) + records_for_owner(profile_id)
    ids = {(r.get("cv") or {}).get("id") for r in records if not r.get("cv_erased_at")}
    ids.discard(None)
    return ids


def records_for_owner(profile_id: str) -> list[dict]:
    """Every saved run record owned by exactly this account, newest first.

    Not `list_for`: that one answers "what may this caller see", which widens
    for an admin and returns summaries. This answers "what belongs to this
    account", which is what an account's own export needs - an admin exporting
    itself must get its own runs, not everyone's - and it returns the whole
    record, trail included. Reads through `load_log`, so a damaged file is
    skipped here exactly as it is everywhere else (#68 item 6).

    An ownerless (pre-2026-10-10) log belongs to nobody resolvable and is
    never exported: it would otherwise land in the first account that asked.
    """
    if not profile_id:
        return []
    records = []
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    for path in config.RUNS_DIR.glob("*.json"):
        data = load_log(path.stem)
        if data is not None and data.get("owner") == profile_id:
            records.append(data)
    records.sort(key=lambda r: r.get("started") or "", reverse=True)
    return records


def list_for(identity: dict, with_mine: bool = False) -> list[dict]:
    """Summaries of saved runs this identity may see, newest first.

    One endpoint serves both the admin Runs view (everything) and the Account
    page (your own) — the filtering has to be right here; the route's
    `?mine=1` only drops rows from this list. `with_mine` adds `mine`, `running` and `export_names`
    per row (the route asks; the pinned base row shape is unchanged).
    """
    runs = []
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    for path in config.RUNS_DIR.glob("*.json"):
        # Through load_log(), not a reader of its own: this list already
        # tolerated a corrupt file while `/log` 500'd on the same one (#68
        # item 6), and its own `if not data` still let a non-empty non-dict
        # log reach owns(), where an admin passes the role check and
        # `data.get` then raises. One tolerant reader, one verdict.
        data = load_log(path.stem)
        if data is None or not owns(data, identity):
            continue
        events = data.get("events", [])
        live = _runs.get(data.get("id"))
        last_type = events[-1].get("type") if events else None
        done = _find_final_event(events)
        final = (done or {}).get("final") or {}
        accepted_unsaved = _OUTCOME.get(last_type) is None and final_accepted_in(events)
        runs.append(
            {
                "id": data.get("id", path.stem),
                "started": data.get("started"),
                "mode": data.get("mode"),
                "job_description": (data.get("job_description") or "")[:120],
                "events": len(events),
                "completed": any(e.get("type") == "run_done" for e in events),
                "cv": data.get("cv"),
                "sample_cv": data.get("sample_cv", False),
                # null for a run that never reached gate 4. Read by no client
                # yet: the run page takes the verdict from run_done's `final`.
                # Kept for a per-row verdict (bugs.md "gate 4" §5b), so a
                # client need not open every run's log (Pipeline Infra B9).
                "review": final.get("review"),
                # RunsView reads this for the open run's download/delete.
                "saved": bool((final.get("export") or {}).get("md")),
                # "done" | "stopped" | "error" | null (still in progress).
                # Additive alongside `completed`, which stays exactly what
                # it already was - a second, more honest field, not a
                # replacement for the first.
                "outcome": _OUTCOME.get(last_type),
                # True only for a gate parked by a worker that is no longer
                # running it - a worker still holding this run in memory is
                # not "interrupted", it's just slow to be answered (bugs.md
                # "gate 4" §7). RunsView shows a Resume action on this.
                # Also True for a run whose final review was accepted and whose
                # worker died before saving it: Resume finishes and saves it
                # (#145.3, owner_decisions T32).
                "interrupted": ((last_type == _PARKED_LAST_EVENT or accepted_unsaved)
                                and (live is None or live["done"])),
                # True for a run whose worker is gone while it was between
                # gates: started (a user's live run was charged), never
                # finished, not parked, so neither `outcome` nor `interrupted` covers it and Resume
                # cannot pick it up (no pending interrupt to resume from).
                # Reachable since worker.run_worker persists at run_started
                # (bugs.md "2026-10-15 (frontend, Round 43)" A1); before
                # that such a run left no log and simply vanished.
                "lost": (bool(events) and _OUTCOME.get(last_type) is None
                         and last_type != _PARKED_LAST_EVENT and not accepted_unsaved
                         and (live is None or live["done"])),
            }
        )
        if with_mine:
            # The route's opt-in (B7 round): True when this identity's own
            # account started the run. An admin sees everyone's runs; only its
            # own say `mine`. Opt-in so the pinned row shape here is unchanged.
            runs[-1]["mine"] = data.get("owner") == identity.get("profile_id")
            # Same opt-in (DEC-291, Frontend 11-24 ask 6): True while a worker
            # in this process still holds the run. `outcome: null` with
            # `running: false` means it ended without an end event (`lost`,
            # `interrupted`, or a damaged log), not "still going".
            runs[-1]["running"] = live is not None and not live["done"]
            # Same opt-in (DEC-401): when this run's CV text was erased, or null.
            runs[-1]["cv_erased_at"] = data.get("cv_erased_at")
            # Same opt-in (DEC-292, Frontend 11-24 ask 3): basenames of the
            # saved files, never the owner folder; {} when nothing is saved.
            export = final.get("export") or {}
            runs[-1]["export_names"] = {
                fmt: PurePosixPath(rel).name
                for fmt, rel in export.items()
                if fmt in ("md", "txt") and isinstance(rel, str) and rel
            }
    # Sort the content, not the container. A run's filename IS its id
    # (uuid4().hex[:8]), so reverse-lexicographic order over random hex is
    # random order — and this list is the one screen whose job is chronology
    # (bugs.md #31). `started` is ISO-8601 and sorts correctly as a string.
    runs.sort(key=lambda r: r.get("started") or "", reverse=True)
    return runs
