#!/usr/bin/env python3
"""
Drives the graph end to end. Invokes, and each time it comes back paused at a
gate, prompts here and resumes with Command(resume=...).

input() lives in the driver, not the gate node. That is what lets the node unwind
so the process can exit while you think. Every pause is checkpointed, so --resume
works from a brand new process.

Usage:
    USE_FAKE_LLM=1 TRACE=0 python scripts/run_graph.py      # offline, no API keys
    python scripts/run_graph.py                             # live providers
    python scripts/run_graph.py --thread my-run             # name the run
    python scripts/run_graph.py --thread my-run --resume    # continue a paused run
    python scripts/run_graph.py --auto-approve              # approve every gate
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from langgraph.types import Command

import config
from agents.supervisor import build_graph
from state.state import GraphState
from utils.checkpointer import make_checkpointer
from utils.final_review import FINAL_GATE, close_run

# SAMPLE_JD = "We need a JAVA data engineer with strong OOps experience."
SAMPLE_JD = " WE need a python data engineer with must have strong MLops experience"
SAMPLE_CV = str(config.CV_DEFAULT_PATH)   # cv_link needs a CV on every run; same default as the backend

VALID_DECISIONS = ("approve", "edit", "reject")


def _line(label: str, value: object) -> None:
    """One summary line, long values truncated."""
    text = "—" if value is None else str(value)
    if len(text) > 100:
        text = text[:100] + "…"
    print(f"  {label:<16}: {text}")


def ask_gate(payload: dict, auto_approve: bool = False) -> dict:
    """
    One gate decision from the terminal.

    The returned dict goes back as Command(resume=...), so its keys have to match
    what human_gate() unpacks: decision / feedback / edited_payload.
    """
    gate = payload.get("gate", "?")
    if auto_approve:
        print(f"\n[gate: {gate}] auto-approved")
        return {"decision": "approve"}

    print(f"\n{'=' * 60}")
    print(f"HUMAN GATE: {gate}   (reviewing '{payload.get('field')}')")
    print(f"{'=' * 60}")
    print(json.dumps(payload.get("value"), indent=2, default=str)[:2000])

    decision = input(f"\nDecision {VALID_DECISIONS}: ").strip().lower()
    while decision not in VALID_DECISIONS:
        print(f"Invalid. Choose one of {VALID_DECISIONS}.")
        decision = input(f"Decision {VALID_DECISIONS}: ").strip().lower()

    answer: dict = {"decision": decision}
    if (feedback := input("Feedback (optional): ").strip()):
        answer["feedback"] = feedback
    if decision == "edit":
        if gate == FINAL_GATE:
            # Gate 4's edit is written back as the final CV, and human_gate's
            # _final_edit only reads edited_payload["content"]. A one-line note
            # here used to be silently dropped: the unedited draft was exported
            # while the terminal said "edit" (bugs_audit_fixed.md #81 item 2). A
            # whole CV does not fit an input() line, so it comes from a file -
            # same contract as run_gated_graph.py.
            path = input("Path to your edited CV (.md; enter to keep the draft): ").strip()
            while path and not Path(path).expanduser().is_file():
                path = input("No such file. Path (enter to keep the draft): ").strip()
            if path:
                answer["edited_payload"] = {"content": Path(path).expanduser().read_text(encoding="utf-8")}
        elif (note := input("What should change? ").strip()):
            answer["edited_payload"] = {"note": note}

    # Gate 2 carries the gap interview. human_gate() reads answer["gap_answers"],
    # keyed by requirement, which is what enrich() looks up. Without this the
    # dict stays empty and profile_enrich early-returns every run.
    if (gaps := payload.get("gap_questions")) and decision != "reject":
        gap_answers = {}
        print(f"\n{len(gaps)} gap question(s) — press enter to skip any.")
        for gap in gaps:
            reply = input(f"  [{gap['requirement']}] {gap['question']}\n  > ").strip()
            if reply:
                gap_answers[gap["requirement"]] = reply
        if gap_answers:
            answer["gap_answers"] = gap_answers
    return answer


def run(app, cfg: dict, thread_id: str, resume: bool, auto_approve: bool) -> dict:
    """Invoke, answer gates until the run finishes.

    The graph and config are built by the caller so that a raise in a late node
    still leaves main() able to close the run out of the checkpoint (#81).
    """
    # Fresh run starts from state, a resumed one picks up the checkpoint and must
    # NOT pass state again or it overwrites what was saved.
    if resume and app.get_state(cfg).created_at is None:
        # No checkpoint -> invoke(None) dies deep inside Pregel with
        # "EmptyInputError: Received no input for __start__". Catch it here where
        # we still know which run was asked for and can name the real threads.
        known = sorted(c.config["configurable"]["thread_id"] for c in app.checkpointer.list(None))
        raise SystemExit(
            f"No checkpointed run named {thread_id!r} — nothing to resume.\n"
            f"  Start it with:  --thread {thread_id}   (drop --resume)\n"
            f"  Known threads:  {', '.join(dict.fromkeys(known)) or '(none yet)'}"
        )
    if not resume and app.get_state(cfg).created_at is not None:
        # gate_feedback only ever appends, so the old run's approvals would still be there
        # at revision 0: no gate would open, and the new CV would be saved as approved.
        raise SystemExit(
            f"A run named {thread_id!r} already exists.\n"
            f"  Continue it:    --thread {thread_id} --resume\n"
            f"  Start fresh:    pick another --thread name"
        )

    payload = None if resume else GraphState(run_id=thread_id, job_description=SAMPLE_JD, cv_path=SAMPLE_CV)
    result = app.invoke(payload, config=cfg)

    while interrupts := result.get("__interrupt__"):
        answer = ask_gate(interrupts[0].value, auto_approve=auto_approve)
        result = app.invoke(Command(resume=answer), config=cfg)

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread", default=None, help="run id (default: random)")
    parser.add_argument("--resume", action="store_true", help="continue a paused run")
    parser.add_argument("--auto-approve", action="store_true", help="approve every gate")
    args = parser.parse_args()

    thread_id = args.thread or f"run-{uuid.uuid4().hex[:8]}"
    if args.resume and not args.thread:
        parser.error("--resume needs --thread <id> (which run to continue)")

    print(f"thread_id: {thread_id}   (resume later with --thread {thread_id} --resume)")

    app = build_graph(checkpointer=make_checkpointer())
    cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": config.RECURSION_LIMIT}

    # A node AFTER gate 4 raising must not lose the CV the human already
    # approved: it is in the checkpoint either way, close_run just reads it out.
    # Same guard run_gated_graph.py and the backend worker have (#81 item 1).
    try:
        result = run(app, cfg, thread_id, resume=args.resume, auto_approve=args.auto_approve)
    except Exception as exc:
        print(f"\n!! the run raised: {type(exc).__name__}: {exc}")
        print("   closing out whatever gate 4 already approved before re-raising...")
        try:
            saved = close_run(app.get_state(cfg).values, owner="cli", run_id=thread_id,
                              live=not config.fake_llm_active())
            print("   saved:", saved.get("export") or "nothing (no approved review yet)")
        except Exception as close_exc:            # never mask the original error
            print(f"   close_run also failed: {type(close_exc).__name__}: {close_exc}")
        raise

    print("\n=== Graph run complete ===")
    print("final stage:", result.get("stage"))

    # 1. jd_analysis
    reqs = result.get("requirements")
    print("\n[jd_analysis] requirements")
    if reqs:
        _line("role_title", reqs.role_title)
        for r in reqs.requirements:
            _line(r.kind, r.text)

    # 2. profile
    evidence = result.get("evidence") or []
    print(f"\n[profile] evidence ({len(evidence)} block(s))")
    for block in evidence:
        _line(block.source_id, block.content)

    # 3. matching
    fit = result.get("fit_report")
    print("\n[matching] fit_report")
    if fit:
        _line("overall_fit", fit.overall_fit)
        _line("must_have_cov", fit.must_have_coverage)

    # 4. document
    doc = result.get("document")
    print("\n[document] draft")
    if doc:
        _line("kind", doc.kind)
        _line("content", doc.content)

    # 5. critic
    crit = result.get("critique")
    print("\n[critic] critique")
    if crit:
        _line("verdict", crit.verdict)

    # 6. verifier
    vr = result.get("verifier_report")
    print("\n[verifier] report")
    if vr:
        _line("status", vr.status)

    # 7. evaluation
    ev = result.get("eval_record")
    print("\n[evaluation] record")
    if ev:
        _line("ats_score", ev.ats_score)

    # 8. gates - the audit trail the append reducer built up
    gates = result.get("gate_feedback") or []
    print(f"\n[gates] {len(gates)} decision(s)")
    for fb in gates:
        _line(fb.gate, f"{fb.decision}" + (f" — {fb.feedback}" if fb.feedback else ""))

    # 9. close the run - the same closing step as run_gated_graph.py and the
    # backend worker: gate 4's outcome -> saved CV + learning record. Without it
    # an approved run through THIS driver left nothing under OUTPUTS_DIR and no
    # learning record, so which driver you picked silently decided whether the
    # run was saved (bugs_audit_fixed.md #81 item 1).
    final = close_run(result, owner="cli", run_id=thread_id, live=not config.fake_llm_active())
    review = final["review"]
    print("\nfinal review:", review and f"{review['decision']} (approved={review['approved']}, "
                                        f"edited={review['edited']}, rounds={review['rounds']})")
    if final["export"]:
        print("saved:", ", ".join(str(config.OUTPUTS_DIR / p) for p in final["export"].values()))
    print("learning:", final["learning"])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
