"""
What happens once the graph has finished: read gate 4's outcome, save the
approved CV, write the review into the learning store. Called after the run
ends by both drivers (backend/runs/worker.py and scripts/run_gated_graph.py),
so the rule lives in one place.

  - approved = the LATEST gate-4 answer is "approve" or "edit". A "reject" only
    reaches the end of a run at the revision cap (decide() stops honouring it),
    and that draft is not saved: the human said no to it.
  - learning: every gate-4 answer goes to knowledge_base/learning/document/
    feedback.jsonl, and a human edit becomes line-level corrections in
    corrections.json. Live runs only: an offline run's draft is fixture text, and
    the store is what future prompts will be built from. Every record names its
    `owner` (the run's account), so it can be found or deleted with the account;
    with no owner nothing is written.
  - Exemplars are NOT written: what is worth keeping is the Evaluation team's call
    (EvalRecord.exemplar_worthy), not something an approval implies.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from collections import Counter
from datetime import datetime

import config
from state.state import Document, GateFeedback, Requirements
from utils.export import _slug, export_document

log = logging.getLogger(__name__)

FINAL_GATE = "gate4_document"   # same name as utils/human_gate.FINAL_GATE
LEARNING_AGENT = "document"      # knowledge_base/learning/document/
MAX_CORRECTIONS = 40             # a full rewrite is one opinion, not 40 lessons
_BULLET = re.compile(r"^\s*(?:[-*•]|#{1,6})\s+")


def _as(model, value):
    """Checkpointed values usually come back as models; accept a dict as well."""
    if value is None or isinstance(value, model):
        return value
    return model.model_validate(value)


def final_answers(values: dict) -> list[GateFeedback]:
    """Every gate-4 answer of the run, oldest first (one per review round)."""
    entries = [_as(GateFeedback, fb) for fb in values.get("gate_feedback") or []]
    return [fb for fb in entries if fb.gate == FINAL_GATE]


def review_outcome(values: dict) -> dict | None:
    """The final review's verdict, or None when gate 4 never answered."""
    answers = final_answers(values)
    if not answers:
        return None
    latest = answers[-1]
    edited = bool((latest.edited_payload or {}).get("draft"))
    return {
        "decision": latest.decision,
        "approved": latest.decision in ("approve", "edit"),
        "edited": edited,
        "revision": latest.revision,
        "rounds": len(answers),
    }


def line_corrections(draft: str, edited: str) -> list[tuple[str, str]]:
    """(before, after) pairs for the lines the human changed.

    Same-size replaced blocks pair line by line; anything else (lines added,
    removed, or a block rewritten into a different number of lines) becomes one
    pair, with "" on the empty side. Markdown markers are stripped, so a record
    reads like the bullets already in the store.
    """
    def clean(lines):
        return [_BULLET.sub("", l).strip() for l in lines]

    a, b = draft.splitlines(), edited.splitlines()
    pairs: list[tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old, new = clean(a[i1:i2]), clean(b[j1:j2])
        if tag == "replace" and len(old) == len(new):
            pairs += [(o, n) for o, n in zip(old, new) if o != n]
        else:
            pairs.append(("\n".join(l for l in old if l), "\n".join(l for l in new if l)))
    return [(o, n) for o, n in pairs if o or n][:MAX_CORRECTIONS]


def _saved_rows(owner: str, run_id: str) -> tuple[Counter, Counter]:
    """What an earlier close of this run already wrote: (feedback, corrections), counted
    because one edit can hold the same correction twice."""
    from learning.store import account_memory

    try:
        memory = account_memory(owner).get(LEARNING_AGENT, {})
        mine = {kind: [r for r in rows if r.get("run_id") == run_id] for kind, rows in memory.items()}
        return (Counter((r.get("gate"), r.get("revision")) for r in mine.get("feedback", [])),
                Counter((r.get("gate"), r.get("revision"), r.get("before"), r.get("after"))
                        for r in mine.get("corrections", [])))
    except (OSError, ValueError, AttributeError, TypeError) as exc:      # the last two: a row that is no record, or a list where a value belongs
        # Unreadable memory must not cost the approved CV's report. The rows are written again.
        log.warning("run %s: could not read the agent memory (%s)", run_id, type(exc).__name__)
        return Counter(), Counter()


def _already(saved: Counter, key: tuple) -> bool:
    """Is one saved row left for `key`? Uses it up."""
    if saved[key] <= 0:
        return False
    saved[key] -= 1
    return True


def record_learning(values: dict, *, run_id: str, owner: str) -> dict | str:
    """Write gate 4's answers into the learning store. Returns how many rows the run has there.

    Safe to call again for the same run: a server that stopped among the rows
    writes only the missing ones the next time (DEC-425, DEC-518).

    These rows hold the candidate's own CV lines, so each one names the account it
    came from (bugs_audit_fixed.md #132, A2). Without an owner a row could never be
    traced back or deleted, so nothing is written and the reason is returned.
    """
    if not (owner or "").strip():
        return "skipped: the run has no owner, and a learning record must name one"

    from learning.store import append_feedback, save_correction

    reqs = _as(Requirements, values.get("requirements"))
    role = reqs.role_title if reqs else None
    saved_feedback, saved_corrections = _saved_rows(owner, run_id)
    feedback_rows = corrections = 0
    for fb in final_answers(values):
        payload = fb.edited_payload or {}
        if not _already(saved_feedback, (fb.gate, fb.revision)):
            append_feedback(LEARNING_AGENT, {
                "owner": owner, "run_id": run_id, "gate": fb.gate, "revision": fb.revision,
                "decision": fb.decision, "feedback": fb.feedback or "",
                "edited": bool(payload.get("draft")), "role": role,
            })
        feedback_rows += 1
        if payload.get("draft") and payload.get("content"):
            reason = fb.feedback or "edited by the candidate at the final review"
            for before, after in line_corrections(payload["draft"], payload["content"]):
                if not _already(saved_corrections, (fb.gate, fb.revision, before, after)):
                    save_correction(LEARNING_AGENT, before, after, reason, extra={
                        "owner": owner, "run_id": run_id, "gate": fb.gate, "revision": fb.revision, "role": role,
                    })
                corrections += 1
    return {"feedback_rows": feedback_rows, "corrections": corrections}


def _first_export_day(owner: str, run_id: str, title: str) -> datetime | None:
    """The date this run's CV was first saved under, or None. File names carry the date, so
    a run closed again on a later day would otherwise leave two copies (DEC-425).

    `title` is the last part of the name export_document gives the file. The whole name is
    matched: by run id alone, run "demo" also found the files of run "demo_2" (#154).
    """
    folder = config.OUTPUTS_DIR / _slug(owner, "unknown")
    for path in sorted(folder.glob(f"????-??-??_{_slug(run_id, 'run')}_{title}.*")):
        try:
            return datetime.strptime(path.name[:10], "%Y-%m-%d")
        except ValueError:
            continue
    return None


def close_run(values: dict, *, owner: str, run_id: str, live: bool) -> dict:
    """Gate 4's outcome -> export + learning record. Returns a JSON-safe summary:

        {"review": {...} | None,
         "export": {"md": "<owner>/<file>.md", "txt": ...} | None,   # relative to OUTPUTS_DIR
         "learning": {"feedback_rows": n, "corrections": n} | "skipped: ..." | "incomplete: ..."}
    """
    review = review_outcome(values)
    summary = {"review": review, "export": None, "learning": None}
    if review is None:
        summary["learning"] = "skipped: the final review never answered"
        return summary

    document = _as(Document, values.get("document"))
    if review["approved"] and document is not None:
        reqs = _as(Requirements, values.get("requirements"))
        role = reqs.role_title if reqs else None
        title = _slug(role, _slug(document.kind, "document"))
        paths = export_document(document, owner=owner, run_id=run_id, role_title=role,
                                when=_first_export_day(owner, run_id, title))
        summary["export"] = {k: p.relative_to(config.OUTPUTS_DIR).as_posix() for k, p in paths.items()}

    if not live:
        summary["learning"] = "skipped: offline run (fixture text must not enter the learning store)"
        return summary
    try:
        summary["learning"] = record_learning(values, run_id=run_id, owner=owner)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        # A damaged file stays damaged on every retry; the CV above is already saved.
        log.warning("run %s: the agent memory is damaged, not every row was saved (%s)", run_id, type(exc).__name__)
        summary["learning"] = "incomplete: the agent memory file is damaged"
    return summary
