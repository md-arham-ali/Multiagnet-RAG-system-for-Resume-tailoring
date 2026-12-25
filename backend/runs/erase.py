"""
Erase a deleted CV's text from its owner's finished runs (owner decision
2026-12-16, `context/owner_decisions.md` C8; DEC-401).

The text of a CV outlives its file in four places per run:

  1. the planner's cached answer, `config.PLAN_CACHE_DIR/<key>.json` (its
     reasons quote CV lines). Its key is in the run's `document` event; a run
     that failed inside that step has no key, so its file is found by time;
  2. the review snapshots, `logs/<run_id>/*_gate*.json` (the whole graph state);
  3. the LangGraph checkpoint rows of that run;
  4. the run log's events, on disk and in this process's memory.

1-3 are deleted. The log stays, so the run still lists with its date, steps and
outcome: only the fields that can hold CV text are blanked, by allow-list, so a
field added later is erased until someone decides it is safe. The log is
cleaned LAST: it is what says the run used this CV and which cache file is its
own, so a failure part way leaves a retry able to find everything again.

Not touched: a tailored CV the user saved (`outputs/`, its own delete), the job
description, the CV's file name, Build-Profile entries, agent memory
(`knowledge_base/learning`, another lane; `context/owner_decisions.md` C9), and
a failed run's raw error text, which can quote a line the model wrote: the
admin-only `error_detail` of the log plane and the server's own output.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import config
from backend import cv_store
from backend.deps import contained_path
from backend.jsonstore import drop_strays, lock_for, update_json
from backend.runs import registry
from backend.runs.worker import erase_checkpoints

log = logging.getLogger("backend")


class RunUnfinished(Exception):
    """A run that has not ended still uses this CV. Nothing was changed."""


class EraseFailed(Exception):
    """Some of the text is still there. Safe to call again."""


# What a step's artifact may keep: nothing here is built from the CV. Any other
# key becomes null (cv_tree, line_links, document, document_patches,
# document_plan and its key, critique, verifier_report, and anything new).
_ARTIFACT_KEEPS = frozenset({
    "stage", "requirements", "evidence", "gap_questions", "fit_report",
    "prompt_versions", "eval_record",
})
# A review's own fields. `changes` and `standing_verdict` quote CV lines.
_GATE_WAIT_KEEPS = frozenset({
    "type", "ts", "gate", "node", "title", "artifact_node", "gap_questions",
    "revision", "max_revisions",
})
_NO_CV_GATES = frozenset({"gate1_requirements", "gate2_evidence", "gate3_fit"})
_KEPT_WHOLE = frozenset({"run_started", "routing", "node_start", "run_stopped"})
_PLAN_KEY = re.compile(r"[0-9a-f]{8,64}")   # utils/plan_cache.py's own rule


def erased_event(event: dict) -> dict:
    """`event` without anything that can hold CV text. Same type, time and step,
    so the trail still reads and folds the same way."""
    kind = event.get("type")
    if kind in ("run_done", "run_error"):
        # Logs from before DEC-254 hold raw exception text; keep its class.
        return {**event, **{k: str(event[k]).split(":", 1)[0]
                            for k in ("error", "final_error") if event.get(k)}}
    if kind in _KEPT_WHOLE:
        return event
    if kind == "node_done":
        artifact = event.get("artifact")
        if not isinstance(artifact, dict):
            return {**event, "artifact": None} if "artifact" in event else event
        return {**event, "artifact": {k: (v if k in _ARTIFACT_KEEPS else None)
                                      for k, v in artifact.items()}}
    if kind == "document_edited":
        return {**event, "artifact": {"document": None}}
    if kind == "gate_wait":
        kept = {k: v for k, v in event.items() if k in _GATE_WAIT_KEEPS}
        if "changes" in event:
            kept["changes"] = []
        if "standing_verdict" in event:
            kept["standing_verdict"] = {}
        return kept
    if kind == "gate_done":
        # What was typed at the final review is about the CV and often quotes it.
        return event if event.get("gate") in _NO_CV_GATES else {**event, "feedback": ""}
    return {k: event[k] for k in ("type", "ts", "node") if k in event}   # unknown: fail closed


def _uses(record: dict, cv_id: str) -> bool:
    return ((record.get("cv") or {}).get("id") == cv_id) and not record.get("cv_erased_at")


def _saved_logs():
    """(run id, log) of every saved run; {} where the log is damaged or gone and
    only its snapshots are left. Not registry.load_log: it answers None for a log
    it cannot read, and a skipped run would keep its text behind a 204. Raises
    OSError for a log that cannot be opened."""
    seen = set()
    for path in config.RUNS_DIR.glob("*.json") if config.RUNS_DIR.is_dir() else ():
        seen.add(path.stem)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue   # just removed with another account
        except OSError as exc:
            log.error("run log %s cannot be read (%s)", path.name, type(exc).__name__)
            raise
        except ValueError:
            data = None
        if not isinstance(data, dict) or not data:
            # Snapshots can still say whose it is. Without any, nobody can.
            log.error("run log %s is damaged; check it and remove it by hand if it stays", path.name)
            data = {}
        yield path.stem, data
    for folder in {p.parent for p in (config.BASE_DIR / "logs").glob("*/*_gate*.json")}:
        if folder.name not in seen:
            yield folder.name, {}


def _runs_with(owner: str, cv_id: str) -> tuple[dict[str, dict], dict[str, dict], int]:
    """(saved logs, in-memory runs) of this account that used this CV, by run
    id, and how many more an earlier try of this same delete already erased. A
    log that cannot be read is {}: it is removed whole, nobody can open it."""
    entry = ((cv_store.export_index(owner) or {}).get("cvs") or {}).get(cv_id) or {}
    # An older stamp belongs to an earlier upload of the same PDF (same id).
    since = entry.get("uploaded_at") or ""
    saved, before = {}, 0
    for run_id, data in _saved_logs():
        if not data:
            if (owner, cv_id) in _snapshot_owners(run_id):
                saved[run_id] = data
        elif data.get("owner") == owner and (data.get("cv") or {}).get("id") == cv_id:
            if not data.get("cv_erased_at"):
                saved[run_id] = data
            elif data["cv_erased_at"] >= since:
                before += 1
    return saved, {r["id"]: r for r in registry.live_for_owner(owner) if _uses(r, cv_id)}, before


def _snapshots(run_id: str) -> list[Path]:
    """The run's review snapshots, written by state/state_utils.py:
    log_state_snapshot. Only the gates' own files: `logs/` holds other things."""
    folder = contained_path(config.BASE_DIR / "logs", run_id)
    return sorted(folder.glob("*_gate*.json")) if folder.is_dir() else []


def _snapshot_states(run_id: str):
    for path in _snapshots(run_id):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue   # just removed with another account
        except ValueError:
            continue   # damaged: still deleted below, just not read
        if isinstance(state, dict):
            yield state


def _snapshot_owners(run_id: str) -> set[tuple[str, str]]:
    # The stored CV is `<owner>/cv/<cv_id>.pdf` (cv_store). Snapshots from before
    # 2026-10-23 name the owner only there.
    paths = [(s, Path(s["cv_path"])) for s in _snapshot_states(run_id) if s.get("cv_path")]
    return {(s.get("profile_id") or p.parent.parent.name, p.stem) for s, p in paths}


def _seconds(event: dict) -> float | None:
    try:
        return datetime.fromisoformat(event["ts"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _drop_plan(key) -> None:
    if isinstance(key, str) and _PLAN_KEY.fullmatch(key):
        (config.PLAN_CACHE_DIR / f"{key}.json").unlink(missing_ok=True)


def _drop_plans(run_id: str, events: list[dict]) -> None:
    """Delete the planner answers this run cached. The planner saves its answer
    before the step ends, so a step that failed afterwards left a file no event
    names: every cache file written while such a step ran goes too. That can take
    another run's file, which only costs one repeated model call later."""
    for state in _snapshot_states(run_id):
        _drop_plan(state.get("document_plan_key"))
    folder = config.PLAN_CACHE_DIR
    for i, event in enumerate(events):
        artifact = event.get("artifact")
        if isinstance(artifact, dict):
            _drop_plan(artifact.get("document_plan_key"))
        after = events[i + 1] if i + 1 < len(events) else {}
        started = event.get("type") == "node_start" and event.get("node") == "document"
        # The log is saved only at a review, so after a restart the steps the
        # process died in are missing from it. That shows as a stop, or as an
        # answered review followed at once by the next one. Look at the whole gap.
        unlogged = (after.get("type") == "run_stopped"
                    or (event.get("type"), after.get("type")) == ("gate_done", "gate_wait"))
        if not (started or unlogged) or after.get("type") == "node_done" or not folder.is_dir():
            continue
        parked = event.get("type") == "gate_wait"
        if parked and event.get("gate") in ("gate1_requirements", "gate2_evidence"):
            continue   # the planner never runs between these and the next review
        start, end = _seconds(event), _seconds(after)
        if start is None:
            continue
        if not parked:
            # An hour covers any step. Without it, a run stopped weeks after it
            # died would empty every account's cache since then. A later review
            # keeps the whole gap: in old logs it may hide an answer given late.
            end = min(end or start + 3600, start + 3600)
        for path in folder.iterdir():
            try:
                written = path.stat().st_mtime
            except FileNotFoundError:
                continue   # renamed or removed by a run working right now
            if start - 2 <= written and (end is None or written <= end + 2):
                path.unlink(missing_ok=True)


def _drop_snapshots(run_id: str) -> None:
    for path in _snapshots(run_id):
        path.unlink(missing_ok=True)
    folder = contained_path(config.BASE_DIR / "logs", run_id)
    if folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()


def _drop_log(run_id: str) -> None:
    path = registry._log_path(run_id)
    with lock_for(path):
        drop_strays(path)
        path.unlink(missing_ok=True)


def _drop_whole(run_id: str, readable: bool) -> None:
    """The log and the snapshots. What says whose run this is goes last, so a
    failure in between leaves the rest findable: the log, or for a log that
    cannot be read, the snapshots."""
    steps = (_drop_snapshots, _drop_log) if readable else (_drop_log, _drop_snapshots)
    for step in steps:
        step(run_id)


def _clean_log(run_id: str, live: dict | None, stamp: str) -> None:
    path = registry._log_path(run_id)

    def apply(data):
        drop_strays(path)
        if not isinstance(data, dict):
            return None, None   # in memory only: its log was never written
        # The longer trail: the last save can have failed (memory is ahead), or
        # a stop was written to the file only.
        events = max(data.get("events") or [], (live or {}).get("events") or [], key=len)
        data["events"] = [erased_event(e) for e in events]
        data["cv_erased_at"] = stamp
        return data, None

    update_json(path, apply, default=None)


def erase_cv(owner: str, cv_id: str) -> int:
    """Erase this CV's text from every finished run of `owner` that used it, and
    say how many it is erased from, earlier attempts included. Call under `registry.owner_lock(owner)`, so no run can start
    on or resume with this CV meanwhile. Raises RunUnfinished before anything is
    changed, or EraseFailed (a log could not be read, or a step failed)."""
    try:
        saved, live, before = _runs_with(owner, cv_id)
    except OSError as exc:
        raise EraseFailed() from exc
    if (any(not r.get("done") for r in live.values())
            or any(run_id not in live and registry.unfinished(r) for run_id, r in saved.items())):
        raise RunUnfinished()
    run_ids = sorted({*saved, *live})
    if not run_ids:
        return before
    try:
        for run_id in run_ids:
            for record in (saved.get(run_id), live.get(run_id)):
                _drop_plans(run_id, (record or {}).get("events") or [])
        erase_checkpoints(run_ids)
        stamp = datetime.now(timezone.utc).isoformat()
        for run_id in run_ids:
            run = live.get(run_id)
            if saved.get(run_id) == {}:
                _drop_whole(run_id, readable=False)
            else:
                _drop_snapshots(run_id)
                _clean_log(run_id, run, stamp)
            if run is not None:
                # In place, item by item: a stream may be reading this list.
                for i, event in enumerate(run["events"]):
                    run["events"][i] = erased_event(event)
                run["gate_answer"] = None   # may hold an edited CV
                run["cv_erased_at"] = stamp
    except Exception as exc:
        # The id and the class only: an exception's text can quote a file.
        log.error("erasing CV %s from its runs failed: %s", cv_id, type(exc).__name__)
        raise EraseFailed() from exc
    return before + len(run_ids)


# --- a whole account's runs (backend/account_delete.py, DEC-402) --------------
def owned_runs(owners: set[str]) -> dict[str, list[dict]]:
    """Every run of an account, by id: its saved log and its in-memory record.
    `owners` is the profile id plus its token ids, which logs from before
    accounts carry as their owner. Raises OSError if a log cannot be read."""
    runs: dict[str, list[dict]] = {}
    for run_id, data in _saved_logs():
        if (data.get("owner") in owners if data
                else any(owner in owners for owner, _ in _snapshot_owners(run_id))):
            runs.setdefault(run_id, []).append(data)
    for owner in owners:
        for run in registry.live_for_owner(owner):
            runs.setdefault(run["id"], []).append(run)
    return runs


def drop_runs(runs: dict[str, list[dict]]) -> None:
    """Delete these runs whole: planner answers, checkpoints, then their files."""
    if not runs:
        return
    for run_id, records in runs.items():
        for record in records:
            events = record.get("events") or []
            if registry.unfinished(record) and events[-1].get("type") != "gate_wait":
                # The process died mid-step: no event closes that gap, so close
                # it here for _drop_plans to look at.
                events = [*events, {"type": "run_stopped", "ts": registry._now()}]
            _drop_plans(run_id, events)
    erase_checkpoints(list(runs))
    for run_id, records in runs.items():
        _drop_whole(run_id, readable=any(records))
