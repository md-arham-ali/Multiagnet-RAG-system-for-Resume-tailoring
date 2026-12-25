import React, { useEffect, useMemo, useRef, useState } from "react";
import { get, post, openEvents } from "../api.js";
import { useAuth } from "../AuthContext.jsx";
import { useCv } from "../CvContext.jsx";
import {
  CV_NEEDED, CV_SAMPLE, RUN_DONE, RUN_STOPPED, RUN_FAILED, RUN_FAILED_PLAIN, RUN_END_SAVED,
  EVIDENCE_SHARED, EVIDENCE_SHARED_HELP, UNSAVED_EDIT_NEW_RUN, STREAM_LOST, streamRefused, RUN_GONE, ACCOUNT_CLOSING, demoLimited, START_SERVER_NO_CV, START_RETRY_SAFE, FOREIGN_RUN_GONE,
  LOST_EDIT_HEADING, RUN_FAILED_OUTSIDE_STEP, runFailedAt, LOST_EDIT_HELP, LOST_EDIT_ERASED_HELP, NO_RUNS_LEFT, RESUME_FAILED, RESUME_UNSAVED_EDIT,
  runsLeftText, CHECK_RUNS_AGAIN, FOREIGN_RUN_BANNER, EVIDENCE_OTHERS, HELD_EDIT_HEADING, HELD_EDIT_HELP, HELD_EDIT_DISCARD, HELD_EDIT_DISCARD_SURE,
  STOP_REASON, RUN_STOPPED_ON_REQUEST, STOP_RUN, STOP_RUN_CONFIRM, STOP_RUN_NO_REFUND, STOP_RUN_OTHERS,
  STOP_RUN_KEEPS_EDIT, STOP_RUN_YES, STOP_RUN_NO, STOPPING, STOP_FAILED, RUN_CUT_OFF, DEMO_ONLY, REJECT_NOT_APPLIED,
} from "../copy.js";
import { canRunLive, stopCostsARun } from "../roles.js";
import { hasUnsavedEdit, useUnsavedEdit } from "../unsavedEdit.js";
import { copyText } from "../clipboard.js";
import CvStrip from "./CvStrip.jsx";
import AgentGraph, { AGENTS, AGENT_TITLES } from "./AgentGraph.jsx";
import StatePanel, { renderArtifact } from "./StatePanel.jsx";
import RunLog, { gateKey } from "./RunLog.jsx";
import ErrorDetails from "./ErrorDetails.jsx";
import GateScreen from "./GateScreen.jsx";
import FinalOutput from "./FinalOutput.jsx";
import Drawer from "./Drawer.jsx";

const SAMPLE_JD =
  "We need a Python data engineer with strong MLOps experience. " +
  "Must have: Python, SQL, ETL pipelines. Nice to have: DeFi or blockchain analytics background.";

// A log holding one of these belongs to a run that is over.
const END_EVENTS = ["run_done", "run_stopped", "run_error"];

const IDLE = {
  statuses: {},
  artifacts: {},
  stubs: {},
  events: [],
  gate: null,
  lastRoute: null,
  unmet: false,
  final: null,
  done: false,
  outcome: null, // "done" | "stopped" | "error" once the run has ended
  // run_error.node: the step that failed. A string names it, null means the error
  // came from outside any step, and undefined means the log predates the field.
  failedNode: undefined,
  endReason: null,
  // run_error.message: the server's plain sentence (since 2026-11-24). null on
  // older logs, which only have the raw `error` text.
  endMessage: null,
  // cv_link's node_done `match_counts`: how many CV lines matched a profile
  // record ({matched, partial, unmatched}); null until the CV Reader has run.
  matchCounts: null,
};

// The line under a run that has ended. Only run_done is "finished".
function endLine(run) {
  const why = run.endReason ? ` — ${run.endReason}` : "";
  if (run.outcome === "error") {
    // Where it failed, only when the server said so (never a guess).
    const where =
      run.failedNode === null
        ? RUN_FAILED_OUTSIDE_STEP
        : typeof run.failedNode === "string" && AGENT_TITLES[run.failedNode]
        ? runFailedAt(AGENT_TITLES[run.failedNode])
        : null;
    // The raw error is not in the sentence: it goes behind a fold (`detail`).
    return {
      text: `${RUN_FAILED}${where ? ` (${where})` : ""}. ${run.endMessage || RUN_FAILED_PLAIN} ${RUN_END_SAVED}`,
      tone: "text-[#f87171]",
      // With the server's own sentence the raw text is only a class name, so it
      // is dropped; an older log has only the raw text, which stays folded.
      detail: run.endMessage ? null : run.endReason || null,
    };
  }
  if (run.outcome === "stopped") {
    const head = run.endReason === STOP_REASON ? RUN_STOPPED_ON_REQUEST : `${RUN_STOPPED}${why}`;
    return { text: `${head}. ${RUN_END_SAVED}`, tone: "text-[#e8b44c]" };
  }
  return { text: RUN_DONE, tone: "text-[#4ade80]" };
}

// Nothing is in progress on a run that has ended or that the server lost. A step
// still "working" was cut off (`cutOff`: "failed" on run_error, else "stopped"),
// and a review still "waiting" will never be answered. Without this their dots
// keep pulsing over a dead run. A run_error with a `node` says which step failed
// (`failedNode`, a string), or that none did (null): then no dot is marked failed
// and a "working" one is just cut off. A log from before that field (undefined)
// has only the step left "working" as a clue, so that one is read as the failure.
function settle(statuses, cutOff, failedNode) {
  const out = { ...statuses };
  if (typeof failedNode === "string") out[failedNode] = "failed";
  for (const [node, status] of Object.entries(out)) {
    if (status === "running") out[node] = failedNode === undefined ? cutOff : "stopped";
    else if (status === "waiting") out[node] = "stopped";
  }
  return out;
}

// Fold one backend event into the view of the run.
function applyEvent(run, ev) {
  const next = {
    ...run,
    statuses: { ...run.statuses },
    artifacts: { ...run.artifacts },
    stubs: { ...run.stubs },
    events: [...run.events, ev],
  };
  switch (ev.type) {
    case "node_start":
      next.statuses[ev.node] = "running";
      break;
    case "node_done": {
      // A rejected fit review re-runs cv_link, which skips re-reading the same
      // CV and returns only its stage. The earlier read is still this run's.
      // The server now says so outright (`unchanged: true`, no artifact); the
      // line_links test still covers logs written before it did.
      const rereadSkipped =
        (ev.unchanged && run.artifacts[ev.node]) ||
        (ev.node === "cv_link" && !ev.artifact?.line_links && run.artifacts.cv_link);
      if (!rereadSkipped) next.artifacts[ev.node] = ev.artifact;
      if (ev.node === "cv_link" && ev.match_counts) next.matchCounts = ev.match_counts;
      // The backend says outright which agents are still placeholders. Run logs
      // written before the flag existed simply have no stub field, so those
      // artifacts go unlabelled rather than mislabelled.
      next.stubs[ev.node] = !!ev.stub;
      const flagged =
        (ev.node === "critic" && ev.artifact?.critique?.verdict === "revise") ||
        (ev.node === "verifier" && ev.artifact?.verifier_report?.status === "fail");
      // An erased run no longer says what the Critic or fact check found.
      const unknown = run.erased && (ev.node === "critic" || ev.node === "verifier");
      next.statuses[ev.node] = unknown ? "ran" : flagged ? "flagged" : "complete";
      break;
    }
    case "gate_wait":
      // artifact_node is the node whose output this gate reviews — for the final
      // gate that is "document", not the verifier the gate sits after. Older run
      // logs predate the field, so fall back to the gate's own node.
      // `ts` keys the review screen so a reopened gate starts with an empty form.
      // gap_questions is gate 2 only, and absent from logs before 2026-08-31.
      next.gate = {
        node: ev.node,
        title: ev.title,
        artifactNode: ev.artifact_node || ev.node,
        ts: ev.ts,
        gapQuestions: ev.gap_questions || [],
        // gate (the gate's own name) and changes (the final review's line diff)
        // arrive from 2026-10-09 on; older logs have neither.
        name: ev.gate || null,
        changes: ev.changes || [],
        // The final review's still-open objections (Critic / fact check); {} when
        // there are none, and absent from older logs.
        standingVerdict: ev.standing_verdict || {},
        // The run's redo budget at this moment (see copy.js redoState); null on older logs.
        revision: Number.isFinite(ev.revision) ? ev.revision : null,
        maxRevisions: Number.isFinite(ev.max_revisions) ? ev.max_revisions : null,
        // How many times this gate has opened in this run, this one included.
        // A reject reopens the same gate with the redone version; gate_wait has
        // no round number yet, so count it from the trail (ev is already in it).
        round: next.events.filter((e) => e?.type === "gate_wait" && gateKey(e) === gateKey(ev)).length,
      };
      // A fact check that failed keeps its red flag while the final review waits.
      if (run.statuses[ev.node] !== "flagged") next.statuses[ev.node] = "waiting";
      break;
    case "gate_done":
      // From here the run only saves the accepted CV; the server refuses a stop
      // (409), so none is offered.
      if (ev.gate === "gate4_document" && ev.decision !== "reject") next.finalAccepted = true;
      next.gate = null;
      // A reject past the redo budget: the step still shows complete, so say it
      // wasn't redone. The final review has its own "not saved" wording.
      if (ev.honoured === false && ev.gate !== "gate4_document") next.unmet = true;
      // The final review sits on the fact check: an erased run has no verdict to show.
      next.statuses[ev.node] =
        run.erased && ev.node === "verifier" ? "ran" : run.statuses[ev.node] === "flagged" ? "flagged" : "complete";
      break;
    case "document_edited":
      // Your own edit at the final review replaced the Writer's draft.
      next.artifacts.document = ev.artifact;
      break;
    case "run_started":
      // Which CV the server resolved for this run: {id, filename}, never its text.
      // sample: the server fell back to its shared sample CV.
      if (ev.cv) next.cv = ev.cv;
      if (ev.sample) next.sampleCv = true;
      break;
    case "routing":
      next.lastRoute = ev.decision.replace("->", "→");
      break;
    case "run_done":
      // final: how the final review ended and where the CV was saved (null on older logs).
      next.final = ev.final || null;
      next.outcome = "done";
      next.done = true;
      // The CV is saved, so an edit sent at the final review is no longer unsaved.
      next.edits = undefined;
      break;
    // A stopped or failed run sends no gate_done, so close any open review here.
    // Otherwise its screen stays up over a run that is over, and hides the log
    // line that says why.
    case "run_stopped":
      next.outcome = "stopped";
      next.endReason = ev.reason || null;
      next.gate = null;
      next.statuses = settle(next.statuses, "stopped");
      next.done = true;
      break;
    case "run_error":
      // final: a CV saved before a later step failed, once the backend sends it.
      next.final = ev.final || null;
      // A saved CV (final.export) settles the edit; a failure before it keeps it.
      if (ev.final?.export) next.edits = undefined;
      next.outcome = "error";
      next.endReason = ev.error || null;
      next.endMessage = ev.message || null;
      // `in` not `??`: null is an answer (outside any step), undefined is an old log.
      next.failedNode = "node" in ev ? ev.node : undefined;
      next.gate = null;
      next.statuses = settle(next.statuses, "failed", next.failedNode);
      next.done = true;
      break;
  }
  return next;
}

// An id for one Start, sent as client_request_id (8-64 characters). randomUUID
// exists only in a secure context (https or localhost), like navigator.clipboard
// (clipboard.js); getRandomValues works everywhere.
function newRequestId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

// run.edits is {gate ts: text}: every unsaved edit of the CV made in this run,
// kept current by GateScreen as you type. The open review shows its own; these
// are the others, as [ts, text], with no review on screen to show them: a Resume
// whose replay hasn't reached theirs, a run that ended mid-edit, a review
// answered elsewhere.
const offScreenEdits = (run) =>
  Object.entries(run?.edits || {}).filter(([ts]) => String(run.gate?.ts) !== ts);

// `run` with the edit of the review `ts` set to `text`, or dropped when null. The
// same object when nothing changes, so reporting it again renders nothing.
function withEdit(run, ts, text) {
  if (!run || (run.edits?.[ts] ?? null) === text) return run;
  const edits = { ...run.edits };
  if (text === null) delete edits[ts];
  else edits[ts] = text;
  return { ...run, edits };
}

// An unsaved edit of the CV that no review is showing. Laid out like
// FinalOutput's box, amber because nothing saved it.
function LostEdit({ text, onDiscard, heading = LOST_EDIT_HEADING, help = LOST_EDIT_HELP }) {
  const [copied, setCopied] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const copy = async () => {
    setCopied(await copyText(text));
    setTimeout(() => setCopied(false), 1500);
  };
  return (
    <div className="border border-[#e8b44c]/40 bg-[#131518] rounded p-5">
      <div className="flex items-center justify-between mb-3">
        <span className="text-[#e8b44c] text-[12px]">{heading}</span>
        <span className="flex gap-2">
          <button
            onClick={copy}
            className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] text-[12px] hover:text-[#d7d9de] hover:border-[#3a3d44]"
          >
            {copied ? "copied ✓" : "Copy"}
          </button>
          {/* Two clicks: there is no other copy of this text. */}
          <button
            onClick={() => (confirming ? onDiscard() : setConfirming(true))}
            onBlur={() => setConfirming(false)}
            className={`px-3 py-1 rounded border text-[12px] ${
              confirming
                ? "border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10"
                : "border-[#26282e] text-[#85888f] hover:text-[#d7d9de] hover:border-[#3a3d44]"
            }`}
          >
            {confirming ? HELD_EDIT_DISCARD_SURE : HELD_EDIT_DISCARD}
          </button>
        </span>
      </div>
      <div className="text-[12px] text-[#e8b44c] mb-2">⚑ {help}</div>
      <pre className="text-[13px] text-[#d7d9de] whitespace-pre-wrap bg-[#0b0c0e] border border-[#26282e] rounded p-3">
        {text}
      </pre>
    </div>
  );
}

// resumeRequest: {id, mode, mine} from Runs' Resume (App.jsx), a new object per click.
export default function PipelineView({ resumeRequest, active, deletedAccounts = 0 }) {
  const [jd, setJd] = useState(SAMPLE_JD);
  const [mode, setMode] = useState("offline");
  const [run, setRun] = useState(null); // null = idle screen
  const [selected, setSelected] = useState(null); // agent whose detail drawer is open
  const [startError, setStartError] = useState(null);
  const [starting, setStarting] = useState(false);
  const [confirmReset, setConfirmReset] = useState(false); // "new run" over an unsaved CV edit
  const [resuming, setResuming] = useState(false);
  const [resumeError, setResumeError] = useState(null);
  // Each holds the run id it is about, so none of them carries over to another run.
  const [stopAsk, setStopAsk] = useState(null);
  const [stopBusy, setStopBusy] = useState(null);
  const [stopError, setStopError] = useState(null); // {id, text}
  const { refresh, identity } = useAuth();
  const cvState = useCv();
  const runIdRef = useRef(null);
  const runRef = useRef(null); // the run as last rendered, for replies that land later
  runRef.current = run;
  const closeRef = useRef(null);
  const startingRef = useRef(false);
  // {id, jd, mode} of a Start not yet known to have started a run.
  const startRequestRef = useRef(null);
  // Signing out unmounts this view: close the run's stream with it, and open no
  // other from a reply that lands afterwards. Either would outlive the account.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      closeRef.current?.();
    };
  }, []);
  // An edit with no review on screen is still unsaved: log out, "new run" and a
  // reload ask before dropping it, as they do while its review is open.
  useUnsavedEdit(offScreenEdits(run).map(([, text]) => text));

  // A deleted CV's text leaves this screen too: the server erased it from the
  // run, and this view still holds it. Dropped at once, then the erased log is
  // read back for the steps and outcome. The delete was only allowed because the
  // run is over, whatever this screen last heard.
  useEffect(() => {
    const id = cvState.deletedCv?.id;
    const shown = runRef.current;
    if (!id || !shown || shown.mine === false || shown.cv?.id !== id) return;
    const runId = runIdRef.current;
    closeRef.current?.();
    const bare = (r) => ({
      ...IDLE, mode: r.mode, mine: r.mine, edits: r.edits, cv: r.cv, final: r.final,
      outcome: r.outcome, done: true, erased: true, fold: (r.fold || 0) + 1,
    });
    setSelected(null);
    setRun((r) => r && bare(r));
    get(`/runs/${runId}/log`)
      .then((log) => {
        if (!mountedRef.current || runIdRef.current !== runId) return;
        setRun((r) => r && (log.events || []).reduce(applyEvent, { ...bare(r), erased: !!log.cv_erased_at }));
      })
      .catch(() => {}); // the screen stays without the trail; Runs has it
  }, [cvState.deletedCv]); // eslint-disable-line react-hooks/exhaustive-deps

  // The admin deleted an account: another account's run on screen may be its, so
  // it leaves. Not while an edit of it is unsaved; an answer then gets the 404.
  useEffect(() => {
    if (!deletedAccounts || runRef.current?.mine !== false || hasUnsavedEdit()) return;
    closeRef.current?.();
    runIdRef.current = null;
    setSelected(null);
    setRun(null);
  }, [deletedAccounts]); // eslint-disable-line react-hooks/exhaustive-deps

  // source_id → text of every record this run's steps put on the stream, every
  // round included (a redo replaces a step's artifact, not the records it cited).
  // Profile Search, Profile Update and the Writer each send theirs as `evidence`.
  // The final review's change cards look up the ids each change cites.
  const evidenceText = useMemo(() => {
    const byId = {};
    for (const ev of run?.events || []) {
      if (ev?.type !== "node_done" || !Array.isArray(ev.artifact?.evidence)) continue;
      for (const block of ev.artifact.evidence) {
        if (block?.source_id && block.content != null) byId[block.source_id] = block.content;
      }
    }
    return byId;
  }, [run?.events]);

  // A user with no CV can't start: there is nothing to tailor. The admin may run
  // on the shared sample instead (design.md D-CV2), and while this server has no
  // CV routes at all, every run uses the sample, so nobody is blocked.
  const needsCv = cvState.status === "ready" && !cvState.cv && identity?.role !== "admin";

  // The mode a Start would use: whatever was picked, someone who can't run live
  // gets demo mode, so "live" is never sent for them.
  const liveAllowed = canRunLive(identity);
  const startMode = liveAllowed ? mode : "offline";

  // T9. Only a user has a limit (the admin's runs_remaining is null), and only a
  // live run spends it: demo runs are free (backend DEC-299). With none left, a
  // live Start is off — except to resend a start whose answer was lost: that
  // reuses its id, and the server hands back the run already paid for.
  const left = identity?.role === "admin" || startMode !== "live" ? null : identity?.runs_remaining;
  const retrying = startRequestRef.current?.jd === jd && startRequestRef.current?.mode === startMode;
  const outOfRuns = left === 0 && !retrying;
  // Runs came back (a grant, a top-up): an earlier "no runs left" is no longer so.
  useEffect(() => {
    if (left !== 0) setStartError((e) => (e === NO_RUNS_LEFT ? null : e));
  }, [left]);
  // Runs granted or approved meanwhile show up when this view is opened again.
  // refresh is a new function each render, so it stays out of the deps.
  useEffect(() => {
    if (active) refresh();
  }, [active]); // eslint-disable-line react-hooks/exhaustive-deps

  // Every POST /runs starts a run that replaces the last one, and a user's live
  // one spends from their allowance, so only one request may be in flight.
  // client_request_id covers what that can't: a request that reached
  // the server but whose answer was lost (unreachable, a proxy error). The next
  // Start with the same job description and mode resends the same id, and the
  // backend hands back the run it already started instead of spending another
  // (backend/routes/runs.py; it remembers only runs that started, for 10
  // minutes). A changed job description or mode gets a new id, because on a
  // repeated id the backend ignores the body and returns the earlier run.
  const start = async () => {
    if (startingRef.current) return;
    startingRef.current = true;
    setStarting(true);
    setStartError(null);
    setResumeError(null);
    setSelected(null);
    const pending = startRequestRef.current;
    const client_request_id = pending && pending.jd === jd && pending.mode === startMode ? pending.id : newRequestId();
    startRequestRef.current = { id: client_request_id, jd, mode: startMode };
    let run_id, runCv, runSample;
    try {
      ({ run_id, cv: runCv, sample: runSample } = await post("/runs", { job_description: jd, mode: startMode, client_request_id }));
    } catch (err) {
      // Stay on the idle screen and say why, rather than hanging on an empty run.
      // 409: the server found no current CV (checked before any run is spent) —
      // this screen's view of the CV was stale, so re-check it.
      if (err.status === 409) cvState.reload();
      // A 4xx started nothing, so there is no lost reply to resend. A 403 is the
      // server saying there are no runs, or that this account can't run live:
      // re-read the identity (the counter).
      if (err.status >= 400 && err.status < 500) startRequestRef.current = null;
      if (err.status === 403) refresh();
      setStartError(
        err.status === 403
          ? // Told apart by the server's sentence: only one of them is "no runs".
            err.detail === "No runs remaining"
            ? NO_RUNS_LEFT
            : err.detail || NO_RUNS_LEFT
          : err.status === 409
          ? // The other 409: this account's delete has begun (DEC-402).
            err.detail === ACCOUNT_CLOSING
            ? err.detail
            : CV_NEEDED
          : err.status === 429
          ? demoLimited(err.detail, err.retryAfter)
          : err.status === 503
          ? START_SERVER_NO_CV
          : err.status === 0 || err.status >= 500
          ? `${err.message || "could not start the run"}. ${START_RETRY_SAFE}`
          : err.message || "could not start the run"
      );
      return;
    } finally {
      startingRef.current = false;
      setStarting(false);
    }
    // Started. The next Start is a new run, so it must not resend this id: for
    // ten minutes the backend would hand this run back instead.
    startRequestRef.current = null;
    // sampleCv: the server says it used its shared sample, or it has no CV routes
    // at all, in which case the worker always tailors the sample.
    setRun({ ...IDLE, mode: startMode, mine: true, cv: runCv || null, sampleCv: !!runSample || cvState.status === "unavailable" });
    openStream(run_id);
    refresh(); // a live run may have spent one — update the header counter
  };

  // Follow one run's events into this view. The server replays the run's whole
  // trail on every connect, so it needs a fresh fold (IDLE): the caller either
  // sets one first, or passes `refold`, which makes one from the run on screen
  // when the first event lands. A refused stream then leaves that run, with its
  // open review and what is typed in it, where it is.
  const openStream = (run_id, refold) => {
    if (!mountedRef.current) return;
    runIdRef.current = run_id;
    // A stream left open would keep folding another run's events into this view.
    if (closeRef.current) closeRef.current();
    closeRef.current = openEvents(
      run_id,
      (ev) => {
        const make = refold;
        refold = null;
        setRun((r) => applyEvent(make ? make(r) : r, ev));
      },
      (err) => {
        // A refused ticket (429) is not a lost connection: retrying at once is
        // refused again, so the screen says how long to wait.
        const wait = err?.status === 429 ? err.retryAfter ?? 0 : null;
        // A 503 is the server refusing in words (an admin's read of another
        // account's run that it couldn't record): show its sentence.
        const why = err?.status === 503 ? err.detail : null;
        // A reconnect refused before its first event still holds the old run:
        // its "server dropped this run" no longer explains anything.
        const back = refold ? { gone: false } : null;
        setRun((r) => (r && !r.done
          ? { ...r, ...back, reconnecting: false, streamLost: true, streamWait: wait, streamWhy: why }
          : r));
        // EventSource can't see a status, so a dead token reads as a dropped
        // stream. One identity probe tells them apart: a 401 there ends the
        // session (AuthContext.refresh); anything else leaves "lost the
        // connection" standing.
        refresh();
      }
    );
  };

  // Pick a run back up: after the stream dropped, after the server lost it (a
  // gate answer's 404), or from Runs. GET /runs says which: `interrupted` means
  // it waits at a review with no worker (a restart), so POST .../resume rebuilds
  // it there, never spending a run. `running` false otherwise means nothing holds
  // it (it ended before a restart, or was cut off), and the stream would 404: its
  // saved log is shown instead. Else reconnecting is enough, and the stream
  // replays the whole trail into a fresh fold, which reopens the same review.
  const resumeRun = async (run_id, fallbackMode, knownMine) => {
    if (resuming) return;
    const shownId = runIdRef.current;
    const sameRun = run_id === shownId;
    // Already on screen, and either connected or over (Runs' "open"): switching
    // to this view was all it needed. A refold would drop what is typed in an
    // open review, or the edit an ended run kept.
    if (sameRun && run && (run.done || (!run.streamLost && !run.gone))) {
      setResumeError(null);
      return;
    }
    // A reconnect of this run is already waiting for its first event.
    if (sameRun && run?.reconnecting) return;
    // A different run would replace this screen, and an unsaved edit with it.
    if (!sameRun && hasUnsavedEdit()) {
      setResumeError(RESUME_UNSAVED_EDIT);
      return;
    }
    setResuming(true);
    setResumeError(null);
    let resumedMode = fallbackMode;
    // Whose run it is (GET /runs `mine`); an unknown one counts as the caller's.
    let mine = sameRun ? run?.mine : undefined;
    let saved = null; // the log's events, for a run nothing holds
    let erased = sameRun && !!run?.erased; // its CV was deleted (DEC-401)
    try {
      // For a run known to be the caller's, ask for own rows only: an admin's
      // full list is recorded as a read of other accounts (DEC-400).
      const own = (sameRun ? run?.mine : knownMine) === true;
      const row = ((await get(own ? "/runs?mine=1" : "/runs")).runs || []).find((r) => r.id === run_id);
      if (!mountedRef.current) return; // signed out meanwhile: resume nothing
      if (row?.mode) resumedMode = row.mode;
      if (row && row.mine !== undefined) mine = row.mine;
      if (row?.cv_erased_at) erased = true;
      if (row?.interrupted) await post(`/runs/${run_id}/resume`);
      else if (row?.running === false) {
        const log = await get(`/runs/${run_id}/log`);
        saved = log.events || [];
        if (log.cv_erased_at) erased = true;
      }
      if (!mountedRef.current) return;
    } catch (err) {
      setResumeError(`${RESUME_FAILED} ${err.detail || err.message}`);
      return;
    } finally {
      setResuming(false);
    }
    // "new run" or a Start meanwhile: the reply is for a screen that has gone.
    if (runIdRef.current !== shownId) return;
    // The old run stayed on screen while we asked: look again before replacing it.
    if (!sameRun && hasUnsavedEdit()) {
      setResumeError(RESUME_UNSAVED_EDIT);
      return;
    }
    setSelected(null);
    setConfirmReset(false);
    // cv and sampleCv come back with the replayed run_started. Unsaved edits of
    // this same run stay, read now rather than before the wait above, and each
    // goes back into its review when the replay reopens it.
    const freshFrom = (r) => ({
      ...IDLE,
      mode: resumedMode || run?.mode || "offline",
      mine,
      erased,
      edits: sameRun ? r?.edits : undefined,
      // Keys the review form. A replayed gate_wait carries the old ts, and if it
      // lands in the same render as the first event, a form already closed as
      // "gone" would otherwise survive with no buttons.
      fold: (r?.fold || 0) + 1,
    });
    if (!saved) {
      // Another run must leave the screen now: its open review would answer to
      // the new run's id.
      if (sameRun && runRef.current) {
        // Cleared by the first event (a fresh fold) or by the refusal.
        setRun((r) => r && { ...r, reconnecting: true });
        openStream(run_id, freshFrom);
      } else {
        setRun(freshFrom);
        openStream(run_id);
      }
      return;
    }
    setRun((r) => {
      const told = saved.reduce(applyEvent, freshFrom(r));
      if (told.done) return told;
      return { ...told, gate: null, statuses: settle(told.statuses, "stopped"), lost: true };
    });
    closeRef.current?.();
    runIdRef.current = run_id;
  };

  // Ends the run on screen. "stopping": a worker holds it and the stream will say
  // run_stopped. "stopped": none did, and only its saved log says so (the stream
  // serves runs in memory only). 409: it has already ended, or it is saving its
  // approved CV and will finish by itself (DEC-295) — the log tells which.
  const stopRun = async () => {
    const id = runIdRef.current;
    if (stopBusy) return;
    setStopBusy(id);
    setStopError(null);
    let status = null;
    let refusal = null;
    try {
      ({ status } = await post(`/runs/${id}/stop`));
    } catch (err) {
      if (err.status !== 409) {
        setStopError({ id, text: `${STOP_FAILED} ${err.detail || err.message}` });
        return;
      }
      refusal = err;
    } finally {
      setStopBusy(null);
      setStopAsk(null);
    }
    // Signed out, or another run (or none) is on screen by now.
    const here = () => mountedRef.current && runIdRef.current === id && runRef.current && !runRef.current.done;
    if (!here()) return;
    if (status === "stopping") {
      if (runRef.current.streamLost) {
        // Reconnect to hear it end. Unsaved edits stay, as on a Resume.
        setRun((r) => r && { ...IDLE, mode: r.mode, mine: r.mine, edits: r.edits, stopping: true });
        openStream(id);
      } else {
        setRun((r) => r && { ...r, stopping: true });
      }
      return;
    }
    let events;
    let wiped = false; // the run's CV was deleted (DEC-401)
    try {
      const log = await get(`/runs/${id}/log`);
      events = log.events;
      wiped = !!log.cv_erased_at;
    } catch (err) {
      if (!status) {
        // Refused (409) and the log can't say more: both reasons, so a failed
        // log read isn't taken for why the stop was refused.
        setStopError({ id, text: [refusal?.detail, err.detail || err.message].filter(Boolean).join(". ") });
        return;
      }
      events = null;
    }
    if (!here()) return;
    // Refused and not over: keep following it. Only a dropped stream is reopened.
    if (refusal && !events.some((e) => END_EVENTS.includes(e.type))) {
      setStopError({ id, text: refusal.detail || refusal.message, soft: true });
      if (runRef.current.streamLost) {
        setRun((r) => r && { ...IDLE, mode: r.mode, mine: r.mine, edits: r.edits, finalAccepted: true });
        openStream(id);
      } else {
        setRun((r) => r && { ...r, finalAccepted: true });
      }
      return;
    }
    closeRef.current?.();
    setRun((r) => {
      if (!r) return r;
      // Without the log, add the one event we know of to what is on screen.
      if (!events) {
        return { ...applyEvent(r, { type: "run_stopped", reason: STOP_REASON }), gone: false, streamLost: false };
      }
      return events.reduce(applyEvent, { ...IDLE, mode: r.mode, mine: r.mine, edits: r.edits, erased: wiped });
    });
  };

  // Runs' Resume. A new object per click, so the same run can be asked twice.
  useEffect(() => {
    if (resumeRequest) resumeRun(resumeRequest.id, resumeRequest.mode, resumeRequest.mine);
  }, [resumeRequest]); // eslint-disable-line react-hooks/exhaustive-deps

  // Answers never go out with a reject: the graph keeps whatever it is sent,
  // so a rejected round's answers would otherwise be saved by the next round.
  // `gate` names the review being answered, so a late click on an old form is
  // refused (409) instead of landing on the next gate. editedContent is the
  // final review's own edit of the CV, sent only with an "edit".
  const answerGate = async (decision, feedback, gapAnswers, { gate, editedContent } = {}) => {
    try {
      await post(`/runs/${runIdRef.current}/gate`, {
        decision,
        feedback,
        gap_answers: decision === "reject" ? {} : gapAnswers || {},
        ...(gate ? { gate } : {}),
        ...(decision === "edit" && editedContent != null ? { edited_content: editedContent } : {}),
      });
      // As on gate_done, from the reply too: the stream may have dropped.
      if (gate === "gate4_document" && decision !== "reject") setRun((r) => (r ? { ...r, finalAccepted: true } : r));
    } catch (err) {
      // 404: the server no longer holds this run (it restarted). Only an answer
      // can tell; the stream can't. GateScreen retires its form on the same
      // error, and the line under the run offers Resume (resumeRun).
      if (err.status === 404) setRun((r) => (r ? { ...r, gone: true, statuses: settle(r.statuses, "stopped") } : r));
      throw err;
    }
  };

  const reset = () => {
    if (closeRef.current) closeRef.current();
    runIdRef.current = null;
    setConfirmReset(false);
    setResumeError(null);
    setRun(null);
  };

  // "new run" asks first while an unsaved edit of the CV is on screen: the open
  // final review after the stream drops or the server loses the run, or the
  // edit an ended run kept (LostEdit).
  const askReset = () => (hasUnsavedEdit() ? setConfirmReset(true) : reset());
  const resetConfirm = (
    <div className="flex items-center gap-2">
      <span className="text-[12px] text-[#e8b44c] mr-1">{UNSAVED_EDIT_NEW_RUN}</span>
      <button
        onClick={reset}
        className="px-3 py-1 rounded border border-[#f87171]/40 text-[#f87171] text-[12px] hover:bg-[#f87171]/10"
      >
        Discard and start over
      </button>
      <button
        onClick={() => setConfirmReset(false)}
        className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] text-[12px] hover:text-[#d7d9de]"
      >
        Stay
      </button>
    </div>
  );

  return (
    <div className="p-4 md:p-6 max-w-5xl">
      <div className="flex items-baseline justify-between mb-5">
        <h1 className="text-[15px] text-[#d7d9de]">Pipeline</h1>
        <span className="text-[11px] text-[#5c5f66]">
          {/* counted, not spelled out — the list grew from seven to eight once
              profile_enrich became a real step */}
          {AGENTS.length} agents, one supervisor, four human checkpoints
        </span>
      </div>

      {/* Above both screens: a Resume from Runs can fail on either. */}
      {resumeError && <div className="text-[12px] text-[#f87171] mb-3">{resumeError}</div>}

      {/* idle: paste a job description, choose mode, start */}
      {!run && (
        <div className="border border-[#26282e] bg-[#131518] rounded p-4">
          <div className="mb-4 pb-3 border-b border-[#26282e]">
            <CvStrip />
            {/* Laid out like the CV strip above it. Your CV is yours; the records
                it is checked and rewritten against are not (copy.js). */}
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] min-w-0 mt-2">
              <span className="text-[#5c5f66] shrink-0">Evidence</span>
              <span className="text-[#3a3d44] shrink-0">·</span>
              <span className="text-[#e8b44c]/80 shrink-0">{EVIDENCE_SHARED}</span>
              <span className="text-[#5c5f66] min-w-0">— {EVIDENCE_SHARED_HELP}</span>
            </div>
          </div>
          <label className="block text-[12px] text-[#85888f] mb-1">Job description</label>
          <textarea
            value={jd}
            onChange={(e) => setJd(e.target.value)}
            rows={5}
            className="w-full bg-[#0b0c0e] border border-[#26282e] rounded p-2 text-[13px] outline-none focus:border-[#3a3d44]"
          />
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 mt-3">
            <button
              onClick={start}
              disabled={!jd.trim() || starting || needsCv || outOfRuns}
              className="px-4 py-1.5 rounded bg-[#d7d9de] text-[#0b0c0e] text-[13px] hover:bg-white disabled:opacity-40"
            >
              {starting ? "starting…" : "Start run"}
            </button>
            {needsCv && <span className="text-[12px] text-[#85888f]">{CV_NEEDED}</span>}
            {outOfRuns ? (
              <span className="text-[12px] text-[#f87171]">
                {NO_RUNS_LEFT}{" "}
                <button type="button" onClick={() => refresh()} className="underline text-[#85888f] hover:text-[#d7d9de]">
                  {CHECK_RUNS_AGAIN}
                </button>
              </span>
            ) : (
              left > 0 && <span className="text-[12px] text-[#5c5f66]">{runsLeftText(left)}</span>
            )}
            {liveAllowed ? (
              <div className="flex gap-1 text-[12px]">
                {["offline", "live"].map((m) => (
                  <button
                    key={m}
                    onClick={() => setMode(m)}
                    className={`px-2.5 py-1 rounded border ${
                      mode === m
                        ? "border-[#85888f] text-[#d7d9de]"
                        : "border-[#26282e] text-[#5c5f66] hover:text-[#85888f]"
                    }`}
                  >
                    {m === "offline" ? "demo mode (no model calls)" : "live model"}
                  </button>
                ))}
              </div>
            ) : (
              <span className="text-[12px] text-[#5c5f66] min-w-0">{DEMO_ONLY}</span>
            )}
          </div>
          {startError && !(outOfRuns && startError === NO_RUNS_LEFT) && (
            <div className="text-[12px] text-[#f87171] mt-3">{startError}</div>
          )}
        </div>
      )}

      {/* active / finished run */}
      {run && (
        <div className="space-y-4">
          {run.mine === false && (
            <div className="border border-[#e8b44c]/40 bg-[#131518] rounded p-3 text-[12px] text-[#e8b44c]">
              {FOREIGN_RUN_BANNER}
            </div>
          )}
          <div className="text-[12px] text-[#5c5f66]">
            {(run.cv || run.sampleCv) && (
              <>
                tailoring:{" "}
                {run.cv ? (
                  <span className="text-[#d7d9de]">{run.cv.filename}</span>
                ) : (
                  <span className="text-[#e8b44c]/80">{CV_SAMPLE}</span>
                )}
                {" · "}
              </>
            )}
            evidence: <span className="text-[#e8b44c]/80">{run.mine === false ? EVIDENCE_OTHERS : EVIDENCE_SHARED}</span>
            {!run.done && !run.stopping && !run.finalAccepted && !run.lost && (
              <>
                {" · "}
                <button
                  onClick={() => { setStopAsk(runIdRef.current); setStopError(null); }}
                  className="underline text-[#85888f] hover:text-[#f87171]"
                >
                  {STOP_RUN}
                </button>
              </>
            )}
          </div>
          {run.unmet && <div className="text-[12px] text-[#e8b44c]">{REJECT_NOT_APPLIED}</div>}
          {run.stopping && !run.done && <div className="text-[12px] text-[#e8b44c]">{STOPPING}</div>}
          {!run.done && !run.stopping && !run.finalAccepted && !run.lost && stopAsk !== null && stopAsk === runIdRef.current && (
            <div className="flex flex-wrap items-center gap-3 text-[12px]">
              <span className="text-[#e8b44c]">
                {[
                  STOP_RUN_CONFIRM,
                  run.mine === false && STOP_RUN_OTHERS,
                  stopCostsARun(identity, run.mode, run.mine) && STOP_RUN_NO_REFUND,
                  Object.keys(run.edits || {}).length > 0 && STOP_RUN_KEEPS_EDIT,
                ].filter(Boolean).join(" ")}
              </span>
              <button
                onClick={stopRun}
                disabled={!!stopBusy}
                className="px-3 py-1 rounded border border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10 disabled:opacity-40"
              >
                {stopBusy ? "stopping…" : STOP_RUN_YES}
              </button>
              <button
                onClick={() => setStopAsk(null)}
                disabled={!!stopBusy}
                className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] hover:text-[#d7d9de] disabled:opacity-40"
              >
                {STOP_RUN_NO}
              </button>
            </div>
          )}
          {!run.done && stopError && stopError.id === runIdRef.current && (
            <div className={`text-[12px] ${stopError.soft ? "text-[#e8b44c]" : "text-[#f87171]"}`}>{stopError.text}</div>
          )}
          <AgentGraph
            statuses={run.statuses}
            selected={selected}
            onSelect={setSelected}
            lastRoute={run.lastRoute}
          />

          {run.gate ? (
            <GateScreen
              key={`${run.fold || 0}:${run.gate.ts}`}
              gate={run.gate}
              demo={run.mode === "offline"}
              artifact={run.artifacts[run.gate.artifactNode]}
              verifierArtifact={run.artifacts.verifier}
              verifierStub={!!run.stubs.verifier}
              matchCounts={run.matchCounts}
              evidenceText={evidenceText}
              onAnswer={answerGate}
              restoredEdit={run.edits?.[run.gate.ts] ?? null}
              // Also called after this screen has gone (a save whose reply lands
              // after gate_done), so the gate is read now, not then.
              onEditChange={((ts) => (text) => setRun((r) => withEdit(r, ts, text)))(run.gate.ts)}
              foreign={run.mine === false}
            />
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-[1fr_280px] gap-4 items-start">
              <StatePanel artifacts={run.artifacts} stubs={run.stubs} onOpenDetail={setSelected} foreign={run.mine === false} erased={run.erased} />
              <RunLog events={run.events} foreign={run.mine === false} />
            </div>
          )}

          {/* The final review stays open after the stream drops (saving still
              works) and after the server loses the run (the text stays, to
              copy), so "new run" asks before throwing an unsaved edit away. */}
          {(run.streamLost || run.gone || run.lost) && !run.done && (
            confirmReset ? (
              resetConfirm
            ) : (
              <div className="flex items-center gap-4">
                <span className="text-[12px] text-[#f87171]">
                  {run.lost ? RUN_CUT_OFF : run.gone ? (run.mine === false ? FOREIGN_RUN_GONE : RUN_GONE) : run.streamWait != null ? streamRefused(run.streamWait) : run.streamWhy || STREAM_LOST}
                </span>
                {!run.lost && (
                  <button
                    onClick={() => resumeRun(runIdRef.current, run.mode)}
                    disabled={resuming || run.reconnecting}
                    className="px-3 py-1 rounded border border-[#6ca0f5]/40 text-[#6ca0f5] text-[12px] hover:bg-[#6ca0f5]/10 disabled:opacity-40"
                  >
                    {resuming || run.reconnecting ? "resuming…" : "Resume"}
                  </button>
                )}
                <button onClick={askReset} className="text-[12px] text-[#85888f] hover:text-[#d7d9de] underline">
                  new run
                </button>
              </div>
            )
          )}

          {offScreenEdits(run).map(([ts, text]) => (
            <LostEdit
              key={ts}
              text={text}
              onDiscard={() => {
                setResumeError(null);
                setRun((r) => withEdit(r, ts, null));
              }}
              // A stop or failure has the box's own wording; otherwise the text
              // may still go back into its review, or may already be saved.
              {...(run.erased
                ? { help: LOST_EDIT_ERASED_HELP }
                : run.outcome === "stopped" || run.outcome === "error" || run.lost
                ? {}
                : { heading: HELD_EDIT_HEADING, help: HELD_EDIT_HELP })}
            />
          ))}

          {run.done && (
            <FinalOutput
              document={run.artifacts.document}
              verifier={run.artifacts.verifier}
              verifierStub={!!run.stubs.verifier}
              stub={run.stubs.document}
              final={run.final}
              runId={runIdRef.current}
              outcome={run.outcome}
              foreign={run.mine === false}
              erased={run.erased}
            />
          )}

          {run.done &&
            (confirmReset ? (
              resetConfirm
            ) : (
              <div className="flex items-center gap-4">
                <div className="min-w-0">
                  <span className={`text-[12px] ${endLine(run).tone}`}>{endLine(run).text}</span>
                  {endLine(run).detail && <ErrorDetails text={endLine(run).detail} />}
                </div>
                <button onClick={askReset} className="text-[12px] text-[#85888f] hover:text-[#d7d9de] underline">
                  new run
                </button>
              </div>
            ))}
        </div>
      )}

      {selected && (
        <Drawer title={AGENT_TITLES[selected]} onClose={() => setSelected(null)}>
          {renderArtifact(selected, run?.artifacts[selected], { detail: true, erased: run?.erased })}
        </Drawer>
      )}
    </div>
  );
}
