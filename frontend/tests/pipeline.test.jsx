import RunLog from "../src/components/RunLog.jsx";
// PipelineView, GateScreen and ChangeList: start, the stream fold, gates, resume,
// reconnect, stop, refusals, erased CVs and deleted accounts.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { mockApi, reply, deferred, installEventSource } from "./helpers.js";
import { AuthProvider, useAuth, accountKey } from "../src/AuthContext.jsx";
import { CvProvider, useCv } from "../src/CvContext.jsx";
import { ApiError } from "../src/api.js";
import { hasUnsavedEdit } from "../src/unsavedEdit.js";
import PipelineView from "../src/components/PipelineView.jsx";
import GateScreen from "../src/components/GateScreen.jsx";
import ChangeList from "../src/components/ChangeList.jsx";
import * as C from "../src/copy.js";

const USER = { identifier: "ali", role: "user", profile_id: "p1", token_id: "t1", runs_remaining: 3 };
const ADMIN = { identifier: "root", role: "admin", profile_id: "admin", runs_remaining: null };
const CV = { id: "cv1", filename: "me.pdf", pages: 2 };
const STARTED = { type: "run_started", cv: { id: "cv1", filename: "me.pdf" } };
const DRAFT = "Built data pipelines";

let auth;
let cvApi;

function CvProbe() {
  cvApi = useCv();
  return null;
}

// As App's Shell does it: the view exists only while signed in.
function Signed({ children }) {
  auth = useAuth();
  if (!auth.identity) return <div>signed out</div>;
  return (
    <CvProvider key={accountKey(auth.identity)}>
      <CvProbe />
      {children}
    </CvProvider>
  );
}

const tree = (props) => (
  <AuthProvider>
    <Signed>
      <PipelineView active {...props} />
    </Signed>
  </AuthProvider>
);

const text = () => document.body.textContent;
const shows = (s) => waitFor(() => expect(text()).toContain(s));
const button = (name) => screen.getByRole("button", { name });
const noButton = (name) => expect(screen.queryByRole("button", { name })).toBeNull();
const click = (name) => fireEvent.click(button(name));
const flush = () => act(() => new Promise((done) => setTimeout(done, 0)));

// The status word under an agent's box in the graph.
const statusOf = (title) =>
  [...document.querySelectorAll("button")].find(
    (b) => b.children.length === 2 && b.firstChild.textContent === title
  )?.lastChild.textContent;

async function mount({ me = USER, cv = CV, routes = {}, props = {} } = {}) {
  localStorage.setItem("agentic.token", "tok");
  const streams = installEventSource();
  const api = mockApi({
    "GET /auth/me": me,
    "GET /profile/cv": { cv },
    "POST /runs": { run_id: "r1", cv },
    "POST /runs/r1/stream-ticket": { ticket: "tk1" },
    "POST /runs/r9/stream-ticket": { ticket: "tk9" },
    ...routes,
  });
  const view = render(tree(props));
  await waitFor(() => expect(cvApi && api.sent("GET", "/profile/cv").length).toBeTruthy());
  await act(async () => {});
  return {
    api,
    streams,
    view,
    update: (next) => view.rerender(tree(next)),
    send: (...events) => events.forEach((ev) => act(() => streams.at(-1).send(ev))),
  };
}

async function start(h) {
  const before = h.streams.length;
  click("Start run");
  await waitFor(() => expect(h.streams.length).toBe(before + 1));
  return h.streams.at(-1);
}

const gate = (name, node, extra = {}) => ({
  type: "gate_wait",
  gate: name,
  node,
  artifact_node: node,
  title: `${name} review`,
  ts: `ts-${name}`,
  ...extra,
});
const written = { type: "node_done", node: "document", artifact: { document: { kind: "cv", content: DRAFT } } };
const finalGate = (extra) => gate("gate4_document", "verifier", { artifact_node: "document", ...extra });
const editor = () => document.querySelector('textarea[rows="22"]');
const feedbackBox = () => screen.getByPlaceholderText(/what is right/);
const typeInto = (el, value) => fireEvent.change(el, { target: { value } });

// Start a run, reach the final review and leave an unsaved edit in its editor.
async function editing(opts) {
  const h = await mount(opts);
  await start(h);
  h.send(STARTED, written, finalGate());
  click("Edit the CV");
  typeInto(editor(), "MY OWN WORDS");
  return h;
}

const leavePrompt = () => {
  const e = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(e);
  return e.defaultPrevented;
};

afterEach(() => {
  cvApi = undefined;
  delete navigator.clipboard;
});

// ---------- Start ----------

describe("Start", () => {
  it("sends the job description, demo mode and a request id, then follows the run", async () => {
    const h = await mount();
    const stream = await start(h);
    const [post] = h.api.sent("POST", "/runs");
    expect(post.body.mode).toBe("offline");
    expect(post.body.job_description).toContain("Python data engineer");
    expect(post.body.client_request_id.length).toBeGreaterThanOrEqual(8);
    expect(post.auth).toBe("Bearer tok");
    expect(stream.url).toBe("/api/runs/r1/events?ticket=tk1");
    expect(text()).toContain("tailoring: me.pdf");
  });

  it("shows a user no live choice, and still lets one with no runs start a demo", async () => {
    const h = await mount({ me: { ...USER, runs_remaining: 0 } });
    noButton("live model");
    expect(text()).toContain(C.DEMO_ONLY);
    expect(text()).not.toContain(C.NO_RUNS_LEFT);
    expect(button("Start run").disabled).toBe(false);
    await start(h);
    expect(h.api.sent("POST", "/runs")[0].body.mode).toBe("offline");
  });

  it("lets an admin start a live run", async () => {
    const h = await mount({ me: ADMIN });
    click("live model");
    await start(h);
    expect(h.api.sent("POST", "/runs")[0].body.mode).toBe("live");
  });

  it("blocks a user with no CV, but not the admin", async () => {
    await mount({ cv: null });
    await shows(C.CV_NEEDED);
    expect(button("Start run").disabled).toBe(true);
  });

  it("lets the admin start with no CV", async () => {
    await mount({ me: ADMIN, cv: null });
    await shows(C.CV_SAMPLE);
    expect(button("Start run").disabled).toBe(false);
  });

  it("says a run used the sample CV when the server has no CV routes", async () => {
    const h = await mount({
      routes: { "GET /profile/cv": reply(404, { detail: "Not Found" }), "POST /runs": { run_id: "r1" } },
    });
    await shows(C.CV_UNAVAILABLE);
    await start(h);
    expect(text()).toContain(`tailoring: ${C.CV_SAMPLE}`);
  });

  it("disables Start for an empty job description", async () => {
    await mount();
    typeInto(document.querySelector('textarea[rows="5"]'), "   ");
    expect(button("Start run").disabled).toBe(true);
  });

  it("sends one request however often Start is pressed", async () => {
    const answer = deferred();
    const h = await mount({ routes: { "POST /runs": () => answer.promise } });
    const startButton = button("Start run");
    act(() => {
      fireEvent.click(startButton);
      fireEvent.click(startButton);
    });
    expect(h.api.sent("POST", "/runs")).toHaveLength(1);
    await act(async () => answer.resolve(reply(200, { run_id: "r1", cv: CV })));
    await waitFor(() => expect(h.streams).toHaveLength(1));
  });

  const failStart = async (answer) => {
    const h = await mount({ routes: { "POST /runs": answer } });
    click("Start run");
    await waitFor(() => expect(button("Start run").disabled).toBe(false));
    return h;
  };
  const again = async (h) => {
    const n = h.api.sent("POST", "/runs").length;
    click("Start run");
    await waitFor(() => expect(h.api.sent("POST", "/runs")).toHaveLength(n + 1));
    await waitFor(() => expect(button("Start run").disabled).toBe(false));
    return h.api.sent("POST", "/runs").map((c) => c.body.client_request_id);
  };

  it.each([
    ["an unreachable server", () => { throw new TypeError("offline"); }],
    ["a 500", reply(500, { detail: "boom" })],
  ])("resends the same request id after %s, and says retrying is safe", async (_name, answer) => {
    const h = await failStart(answer);
    expect(text()).toContain(C.START_RETRY_SAFE);
    const ids = await again(h);
    expect(ids[1]).toBe(ids[0]);
  });

  it("uses a new request id after a refusal", async () => {
    const h = await failStart(reply(400, { detail: "too short" }));
    expect(text()).toContain("400 too short");
    expect(text()).not.toContain(C.START_RETRY_SAFE);
    const ids = await again(h);
    expect(ids[1]).not.toBe(ids[0]);
  });

  it("uses a new request id when the job description changed", async () => {
    const h = await failStart(reply(500, { detail: "boom" }));
    typeInto(document.querySelector('textarea[rows="5"]'), "another job");
    const ids = await again(h);
    expect(ids[1]).not.toBe(ids[0]);
  });

  it.each([
    [403, "No runs remaining", C.NO_RUNS_LEFT],
    [403, "Live runs are for admins", "Live runs are for admins"],
    [409, "no current cv", C.CV_NEEDED],
    [409, C.ACCOUNT_CLOSING, C.ACCOUNT_CLOSING],
    [503, "No CV is configured on the server.", C.START_SERVER_NO_CV],
  ])("explains a %s (%s) and stays on the start screen", async (status, detail, shown) => {
    const h = await failStart(reply(status, { detail }));
    expect(text()).toContain(shown);
    expect(text()).toContain("Job description");
    expect(h.streams).toHaveLength(0);
  });

  it("says when a start refused with 429 can be tried again", async () => {
    const h = await failStart(reply(429, { detail: "Demo limit reached.", retry_after: 90 }));
    expect(text()).toContain(C.demoLimited("Demo limit reached.", 90));
    expect(text()).not.toContain(C.START_RETRY_SAFE);
    expect(h.streams).toHaveLength(0);
    const ids = await again(h);
    expect(ids[1]).not.toBe(ids[0]);
  });

  it("re-reads the CV after a 409 and the identity after a 403", async () => {
    let status = 409;
    const h = await mount({ routes: { "POST /runs": () => reply(status, { detail: "no" }) } });
    const cvReads = h.api.sent("GET", "/profile/cv").length;
    click("Start run");
    await waitFor(() => expect(h.api.sent("GET", "/profile/cv").length).toBe(cvReads + 1));
    await waitFor(() => expect(button("Start run").disabled).toBe(false));
    status = 403;
    const meReads = h.api.sent("GET", "/auth/me").length;
    click("Start run");
    await waitFor(() => expect(h.api.sent("GET", "/auth/me").length).toBe(meReads + 1));
  });

  it("re-reads the identity when the view is opened again", async () => {
    const h = await mount();
    const before = h.api.sent("GET", "/auth/me").length;
    h.update({ active: false });
    h.update({ active: true });
    await waitFor(() => expect(h.api.sent("GET", "/auth/me").length).toBe(before + 1));
  });
});

// ---------- the stream fold ----------

describe("folding the stream", () => {
  it("shows each agent's state, routing and artifacts", async () => {
    const h = await mount();
    await start(h);
    h.send(STARTED, { type: "node_start", node: "jd_analysis" });
    expect(statusOf("Job Analysis")).toBe("working");
    h.send(
      { type: "node_done", node: "jd_analysis", artifact: { requirements: { role_title: "Data Engineer" } }, stub: true },
      { type: "routing", decision: "supervisor -> profile" },
      { type: "node_done", node: "critic", artifact: { critique: { verdict: "revise", items: [] } } },
      { type: "node_done", node: "verifier", artifact: { verifier_report: { status: "fail" } } }
    );
    expect(statusOf("Job Analysis")).toBe("complete");
    expect(statusOf("Reviewer")).toBe("flagged");
    expect(statusOf("Fact Check")).toBe("flagged");
    expect(statusOf("Writer")).toBe("idle");
    expect(text()).toContain("routing: supervisor → profile");
    expect(text()).toContain("Data Engineer");
    expect(text()).toContain(C.STUB_NOTE);
  });

  it("keeps the earlier CV read when a redo skips reading it again", async () => {
    const h = await mount();
    await start(h);
    const read = { cv_tree: { source_file: "me.pdf" }, line_links: [{ node_id: "exp.0", status: "matched", text: "x" }] };
    h.send(
      { type: "node_done", node: "cv_link", artifact: read },
      { type: "node_done", node: "cv_link", unchanged: true },
      { type: "node_done", node: "cv_link", artifact: { stage: "linked" } }
    );
    expect(text()).toContain("lines checked1");
  });

  it("opens and closes an agent's detail drawer", async () => {
    const h = await mount();
    await start(h);
    h.send({ type: "node_done", node: "jd_analysis", artifact: { requirements: { role_title: "Data Engineer" } } });
    fireEvent.click(screen.getByText("detail →"));
    expect(button("close ✕")).toBeTruthy();
    click("close ✕");
    noButton("close ✕");
  });

  it("calls only run_done finished", async () => {
    const h = await mount();
    await start(h);
    h.send(STARTED, written, { type: "run_done", final: { review: { approved: true } } });
    expect(text()).toContain(C.RUN_DONE);
    expect(text()).toContain("final output");
    noButton(C.STOP_RUN);
    click("new run");
    expect(button("Start run")).toBeTruthy();
  });

  it.each([
    [C.STOP_REASON, `${C.RUN_STOPPED_ON_REQUEST}. ${C.RUN_END_SAVED}`],
    ["too many steps", `${C.RUN_STOPPED} — too many steps. ${C.RUN_END_SAVED}`],
  ])("a stopped run (%s) settles the dots and closes the open review", async (reason, line) => {
    const h = await mount();
    await start(h);
    h.send({ type: "node_start", node: "profile" }, gate("gate1_requirements", "jd_analysis"));
    expect(statusOf("Job Analysis")).toBe("waiting for input");
    h.send({ type: "run_stopped", reason });
    expect(text()).toContain(line);
    expect(statusOf("Profile Search")).toBe("stopped");
    expect(statusOf("Job Analysis")).toBe("stopped");
    noButton("Approve");
  });

  const failed = async (error) => {
    const h = await mount();
    await start(h);
    h.send({ type: "node_start", node: "document" }, { type: "run_error", ...error });
    return h;
  };

  it("names the failed step and shows the server's sentence without the raw error", async () => {
    await failed({ node: "document", message: "The writer gave up.", error: "KeyError: secretkey" });
    expect(text()).toContain(
      `${C.RUN_FAILED} (${C.runFailedAt("Writer")}). The writer gave up. ${C.RUN_END_SAVED}`
    );
    expect(statusOf("Writer")).toBe("failed");
    expect(text()).not.toContain("secretkey");
    expect(document.querySelector("details")).toBeNull();
  });

  it("marks no step failed when the error came from outside any step", async () => {
    await failed({ node: null, message: "It broke." });
    expect(text()).toContain(C.RUN_FAILED_OUTSIDE_STEP);
    expect(statusOf("Writer")).toBe("stopped");
  });

  it("reads an old log's working step as the failure and folds the raw error away", async () => {
    await failed({ error: "KeyError: oldraw" });
    expect(text()).toContain(`${C.RUN_FAILED}. ${C.RUN_FAILED_PLAIN} ${C.RUN_END_SAVED}`);
    expect(statusOf("Writer")).toBe("failed");
    const folds = [...document.querySelectorAll("details")];
    expect(folds.length).toBeGreaterThan(0);
    expect(folds.every((d) => !d.open && d.textContent.includes("oldraw"))).toBe(true);
  });
});

// ---------- gates through the view ----------

describe("answering a review", () => {
  const atGate = async (ev, routes = {}) => {
    const h = await mount({ routes: { "POST /runs/r1/gate": {}, ...routes } });
    await start(h);
    h.send(STARTED, ev);
    return h;
  };
  const body = (h) => h.api.sent("POST", "/runs/r1/gate")[0].body;

  it("approves by name and retires the form", async () => {
    const h = await atGate(gate("gate1_requirements", "jd_analysis"));
    click("Approve");
    await shows(C.GATE_SENT);
    expect(body(h)).toEqual({ decision: "approve", feedback: "", gap_answers: {}, gate: "gate1_requirements" });
    noButton("Approve");
    noButton("Reject");
  });

  it("sends a note as an edit with no edited CV", async () => {
    const h = await atGate(gate("gate1_requirements", "jd_analysis"));
    expect(button(C.GATE_APPROVE_WITH_NOTE).disabled).toBe(true);
    typeInto(feedbackBox(), "add SQL");
    click(C.GATE_APPROVE_WITH_NOTE);
    await shows(C.GATE_SENT);
    expect(body(h)).toEqual({ decision: "edit", feedback: "add SQL", gap_answers: {}, gate: "gate1_requirements" });
  });

  const questions = [
    { requirement: "DeFi", question: "First DeFi question" },
    { requirement: "DeFi", question: "Second DeFi question" },
    { requirement: "SQL", question: "SQL question" },
  ];
  const gapGate = gate("gate2_evidence", "profile", { gap_questions: questions });

  it("asks once per requirement and sends only filled, trimmed answers", async () => {
    const h = await atGate(gapGate);
    expect(text()).not.toContain("Second DeFi question");
    expect(text()).toContain(C.GAP_DEMO_NOTE);
    typeInto(screen.getByLabelText(/First DeFi question/), "  I built an indexer  ");
    typeInto(screen.getByLabelText(/SQL question/), "   ");
    click("Approve");
    await shows(C.GATE_SENT);
    expect(body(h).gap_answers).toEqual({ DeFi: "I built an indexer" });
  });

  it("never sends gap answers with a reject", async () => {
    const h = await atGate(gapGate);
    typeInto(screen.getByLabelText(/SQL question/), "yes");
    click("Reject");
    await shows(C.GATE_SENT);
    expect(body(h).decision).toBe("reject");
    expect(body(h).gap_answers).toEqual({});
  });

  it("opens a redone review with an empty form and its round", async () => {
    const h = await atGate(gate("gate1_requirements", "jd_analysis"));
    typeInto(feedbackBox(), "redo it");
    h.send(
      { type: "gate_done", gate: "gate1_requirements", node: "jd_analysis", decision: "reject" },
      gate("gate1_requirements", "jd_analysis", { ts: "ts-later" })
    );
    expect(feedbackBox().value).toBe("");
    expect(text()).toContain(C.gateReopened(2));
  });

  const rejected = (name, node, extra = {}) => ({
    type: "gate_done",
    gate: name,
    node,
    decision: "reject",
    ...extra,
  });

  it("says a reject past the redo budget was not applied, and keeps saying it", async () => {
    const h = await atGate(gate("gate1_requirements", "jd_analysis"));
    expect(text()).not.toContain(C.REJECT_NOT_APPLIED);
    h.send(rejected("gate1_requirements", "jd_analysis", { honoured: false }));
    expect(text()).toContain(C.REJECT_NOT_APPLIED);
    h.send(written, finalGate(), { type: "gate_done", gate: "gate4_document", node: "verifier", decision: "approve" });
    expect(text()).toContain(C.REJECT_NOT_APPLIED);
  });

  const fitAnswer = [[gate("gate1_requirements", "jd_analysis")], "gate1_requirements", "jd_analysis"];
  it.each([
    ["was honoured", ...fitAnswer, { honoured: true }],
    ["does not say (older log)", ...fitAnswer, {}],
    ["is at the final review", [written, finalGate()], "gate4_document", "verifier", { honoured: false }],
  ])("shows no such notice when the reject %s", async (_n, events, name, node, extra) => {
    const h = await mount();
    await start(h);
    h.send(STARTED, ...events);
    expect(button("Reject")).toBeTruthy();
    h.send(rejected(name, node, extra));
    noButton("Reject"); // the event was folded in
    expect(text()).not.toContain(C.REJECT_NOT_APPLIED);
  });

  const unmetDone = rejected("gate1_requirements", "jd_analysis", { honoured: false });

  it("drops the unapplied-reject notice on a new run", async () => {
    const h = await atGate(gate("gate1_requirements", "jd_analysis"));
    h.send(unmetDone, { type: "run_done" });
    expect(text()).toContain(C.REJECT_NOT_APPLIED);
    click("new run");
    await start(h);
    h.send(STARTED);
    expect(button(C.STOP_RUN)).toBeTruthy(); // the new run is on screen
    expect(text()).not.toContain(C.REJECT_NOT_APPLIED);
  });

  it("refolds the unapplied-reject notice from the replay after a reconnect", async () => {
    const h = await atGate(gate("gate1_requirements", "jd_analysis"), {
      "GET /runs": { runs: [{ id: "r1", mode: "offline", mine: true, running: true, outcome: null }] },
    });
    h.send(unmetDone);
    await act(async () => h.streams[0].fail());
    click("Resume");
    await waitFor(() => expect(h.streams).toHaveLength(2));
    h.send(STARTED); // a fresh fold: nothing carried over
    expect(text()).not.toContain(C.REJECT_NOT_APPLIED);
    h.send(gate("gate1_requirements", "jd_analysis"), unmetDone);
    expect(text()).toContain(C.REJECT_NOT_APPLIED);
  });

  it("shows the unapplied-reject notice for a run resumed from its saved log", async () => {
    const h = await mount({
      routes: {
        "GET /runs": { runs: [{ id: "r9", mode: "offline", mine: true, running: false, outcome: null }] },
        "GET /runs/r9/log": { events: [STARTED, gate("gate1_requirements", "jd_analysis"), unmetDone] },
      },
    });
    h.update({ resumeRequest: { id: "r9", mode: "offline", mine: true } });
    await shows(C.REJECT_NOT_APPLIED);
    expect(h.streams).toHaveLength(0);
  });

  it("offers Resume once an answer finds the run gone", async () => {
    await atGate(gate("gate1_requirements", "jd_analysis"), {
      "POST /runs/r1/gate": reply(404, { detail: "Unknown run" }),
    });
    click("Approve");
    await shows(C.GATE_GONE);
    expect(text()).toContain(C.RUN_GONE);
    expect(statusOf("Job Analysis")).toBe("stopped");
    expect(button("Resume").disabled).toBe(false);
  });

  it("warns at the final review when no CV line was matched", async () => {
    const h = await mount();
    await start(h);
    h.send(
      { type: "node_done", node: "cv_link", artifact: { line_links: [] }, match_counts: { matched: 0, partial: 0, unmatched: 4 } },
      written,
      finalGate()
    );
    expect(text()).toContain(C.FINAL_NOTHING_MATCHED);
  });

  it("gives each change card the records this run put on the stream, every round", async () => {
    const h = await mount();
    await start(h);
    const search = (source_id, content) => ({
      type: "node_done",
      node: "profile",
      artifact: { evidence: [{ source_id, content }] },
    });
    h.send(
      search("s1", "First round record"),
      search("s2", "Second round record"),
      written,
      finalGate({
        changes: [{ node_id: "n1", where: "Experience", before: "a", after: "b", evidence_ids: ["s1", "s2", "nope"] }],
      })
    );
    fireEvent.click(screen.getByText(new RegExp("records it cites")));
    expect(text()).toContain("First round record");
    expect(text()).toContain("Second round record");
    expect(text()).toContain(C.CHANGE_RECORD_MISSING);
  });
});

// ---------- unsaved edits of the CV ----------

describe("an unsaved edit of the CV", () => {
  it("is held, and a reload asks first", async () => {
    await editing();
    expect(hasUnsavedEdit()).toBe(true);
    expect(leavePrompt()).toBe(true);
  });

  it("stays held after it is sent, until the run says it finished", async () => {
    const h = await editing({ routes: { "POST /runs/r1/gate": {} } });
    click("Save my edits and finish");
    await shows(C.GATE_SENT);
    expect(h.api.sent("POST", "/runs/r1/gate")[0].body).toEqual({
      decision: "edit",
      feedback: "",
      gap_answers: {},
      gate: "gate4_document",
      edited_content: "MY OWN WORDS",
    });
    h.send({ type: "gate_done", gate: "gate4_document", node: "verifier", decision: "edit", edited: true });
    expect(text()).toContain(C.HELD_EDIT_HEADING);
    expect(hasUnsavedEdit()).toBe(true);
    h.send({ type: "run_done", final: { review: { approved: true, edited: true } } });
    expect(text()).not.toContain(C.HELD_EDIT_HEADING);
    expect(hasUnsavedEdit()).toBe(false);
  });

  it("is released when discarded, and an approve then sends no CV", async () => {
    const h = await editing({ routes: { "POST /runs/r1/gate": {} } });
    click("Cancel");
    click("Discard");
    expect(hasUnsavedEdit()).toBe(false);
    click("Approve");
    await shows(C.GATE_SENT);
    expect(h.api.sent("POST", "/runs/r1/gate")[0].body.edited_content).toBeUndefined();
  });

  it.each([
    ["stopped", { type: "run_stopped", reason: "x" }],
    ["failed", { type: "run_error", node: null }],
  ])("is kept to copy when the run %s under it", async (_n, ending) => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const h = await editing();
    h.send(ending);
    expect(editor()).toBeNull();
    expect(text()).toContain(C.LOST_EDIT_HEADING);
    expect(text()).toContain(C.LOST_EDIT_HELP);
    expect(text()).toContain("MY OWN WORDS");
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Copy" })[0]));
    expect(writeText).toHaveBeenCalledWith("MY OWN WORDS");
  });

  it("is dropped by a failure that came after the CV was saved", async () => {
    const h = await editing();
    h.send({ type: "run_error", node: null, final: { export: { md: "o/a.md", txt: "o/a.txt" } } });
    expect(text()).not.toContain("MY OWN WORDS");
    expect(hasUnsavedEdit()).toBe(false);
  });

  it("is discarded only on a second click", async () => {
    const h = await editing();
    h.send({ type: "run_stopped", reason: "x" });
    click(C.HELD_EDIT_DISCARD);
    expect(text()).toContain("MY OWN WORDS");
    click(C.HELD_EDIT_DISCARD_SURE);
    expect(text()).not.toContain("MY OWN WORDS");
    expect(hasUnsavedEdit()).toBe(false);
  });

  it("makes 'new run' ask first", async () => {
    const h = await editing();
    h.send({ type: "run_stopped", reason: "x" });
    click("new run");
    expect(text()).toContain(C.UNSAVED_EDIT_NEW_RUN);
    click("Stay");
    expect(text()).toContain("MY OWN WORDS");
    click("new run");
    click("Discard and start over");
    expect(button("Start run")).toBeTruthy();
    expect(hasUnsavedEdit()).toBe(false);
  });

  it("stays on screen, marked as sent nowhere, when the CV is deleted", async () => {
    const h = await editing({ routes: { "GET /runs/r1/log": { events: [], cv_erased_at: "now" } } });
    h.send({ type: "run_stopped", reason: "x" });
    await act(async () => cvApi.noteDeleted("cv1"));
    expect(text()).toContain(C.LOST_EDIT_ERASED_HELP);
    expect(text()).toContain("MY OWN WORDS");
  });
});

// ---------- dropped streams and refused tickets ----------

describe("losing the stream", () => {
  it("says so, offers Resume and checks the session", async () => {
    const h = await mount();
    const stream = await start(h);
    h.send(STARTED);
    const before = h.api.sent("GET", "/auth/me").length;
    await act(async () => stream.fail());
    expect(stream.closed).toBe(true);
    expect(text()).toContain(C.STREAM_LOST);
    expect(button("Resume")).toBeTruthy();
    expect(h.api.sent("GET", "/auth/me").length).toBe(before + 1);
  });

  it.each([
    [429, { detail: "slow", retry_after: 30 }, C.streamRefused(30)],
    [503, { detail: "The read could not be recorded." }, "The read could not be recorded."],
  ])("shows why a ticket was refused with %s", async (status, answer, shown) => {
    const h = await mount({ routes: { "POST /runs/r1/stream-ticket": reply(status, answer) } });
    click("Start run");
    await shows(shown);
    expect(text()).not.toContain(C.STREAM_LOST);
    expect(h.streams).toHaveLength(0);
  });

  const lost = async (h) => {
    await act(async () => h.streams[0].fail());
  };
  const ownRow = { runs: [{ id: "r1", mode: "offline", mine: true, running: true, outcome: null }] };

  it("keeps the run on screen while reconnecting, and puts the edit back in its review", async () => {
    const h = await editing({ routes: { "GET /runs": ownRow } });
    await lost(h);
    click("Resume");
    await waitFor(() => expect(h.streams).toHaveLength(2));
    expect(h.api.calls.some((c) => c.full === "/runs?mine=1")).toBe(true);
    expect(h.api.sent("POST", "/runs/r1/resume")).toHaveLength(0);
    expect(editor().value).toBe("MY OWN WORDS");
    expect(button("resuming…").disabled).toBe(true);
    h.send(STARTED, written);
    expect(text()).not.toContain(C.STREAM_LOST);
    expect(text()).toContain("MY OWN WORDS");
    h.send(finalGate());
    expect(editor().value).toBe("MY OWN WORDS");
  });

  it("asks the server to resume an interrupted run before reconnecting", async () => {
    const h = await mount({
      routes: {
        "GET /runs": { runs: [{ ...ownRow.runs[0], running: false, interrupted: true }] },
        "POST /runs/r1/resume": {},
      },
    });
    await start(h);
    await lost(h);
    click("Resume");
    await waitFor(() => expect(h.streams).toHaveLength(2));
    expect(h.api.sent("POST", "/runs/r1/resume")).toHaveLength(1);
    expect(h.api.sent("GET", "/runs/r1/log")).toHaveLength(0);
  });

  it("leaves the open review and its note in place when the reconnect is refused", async () => {
    const h = await mount({ routes: { "GET /runs": ownRow } });
    await start(h);
    h.send(gate("gate1_requirements", "jd_analysis"));
    typeInto(feedbackBox(), "half typed");
    await lost(h);
    h.api.on("POST /runs/r1/stream-ticket", reply(429, { detail: "slow", retry_after: 5 }));
    click("Resume");
    await shows(C.streamRefused(5));
    expect(feedbackBox().value).toBe("half typed");
    expect(button("Resume").disabled).toBe(false);
  });

  it("says why a resume was refused", async () => {
    const h = await mount({ routes: { "GET /runs": reply(500, { detail: "list broke" }) } });
    await start(h);
    await lost(h);
    click("Resume");
    await shows(`${C.RESUME_FAILED} list broke`);
    expect(h.streams).toHaveLength(1);
  });
});

// ---------- Resume from Runs ----------

describe("Resume from Runs", () => {
  const ask = (h, request) => h.update({ resumeRequest: { id: "r9", mode: "offline", mine: true, ...request } });
  const row = (extra) => ({ runs: [{ id: "r9", mode: "offline", mine: true, outcome: null, ...extra }] });

  it("resumes an interrupted run", async () => {
    const h = await mount({ routes: { "GET /runs": row({ interrupted: true }), "POST /runs/r9/resume": {} } });
    ask(h);
    await waitFor(() => expect(h.streams).toHaveLength(1));
    expect(h.api.sent("POST", "/runs/r9/resume")).toHaveLength(1);
    expect(h.api.sent("POST", "/runs")).toHaveLength(0);
    expect(h.streams[0].url).toContain("/api/runs/r9/events");
  });

  it("shows the saved log of a run nothing holds, with no Resume or Stop", async () => {
    const h = await mount({
      routes: {
        "GET /runs": row({ running: false }),
        "GET /runs/r9/log": { events: [STARTED, { type: "node_start", node: "document" }] },
      },
    });
    ask(h);
    await shows(C.RUN_CUT_OFF);
    expect(statusOf("Writer")).toBe("stopped");
    noButton("Resume");
    noButton(C.STOP_RUN);
    expect(h.streams).toHaveLength(0);
    click("new run");
    expect(button("Start run")).toBeTruthy();
  });

  it("shows how a finished run ended from its log", async () => {
    const h = await mount({
      routes: { "GET /runs": row({ running: false }), "GET /runs/r9/log": { events: [STARTED, { type: "run_done" }] } },
    });
    ask(h);
    await shows(C.RUN_DONE);
    expect(text()).not.toContain(C.RUN_CUT_OFF);
  });

  it("labels another account's run and reads the full list for it", async () => {
    const h = await mount({ me: ADMIN, routes: { "GET /runs": row({ mine: false, running: true }) } });
    ask(h, { mine: false });
    await waitFor(() => expect(h.streams).toHaveLength(1));
    expect(text()).toContain(C.FOREIGN_RUN_BANNER);
    expect(text()).toContain(C.EVIDENCE_OTHERS);
    expect(h.api.calls.filter((c) => c.path === "/runs" && c.method === "GET").map((c) => c.full)).toEqual(["/runs"]);
  });

  it("does nothing for the run already connected on screen", async () => {
    const h = await mount();
    await start(h);
    await act(async () => ask(h, { id: "r1" }));
    expect(h.api.calls.filter((c) => c.method === "GET" && c.path === "/runs")).toHaveLength(0);
    expect(h.streams).toHaveLength(1);
  });

  it("refuses to replace an unsaved edit with another run", async () => {
    const h = await editing();
    await act(async () => ask(h));
    expect(text()).toContain(C.RESUME_UNSAVED_EDIT);
    expect(editor().value).toBe("MY OWN WORDS");
    expect(h.api.calls.filter((c) => c.method === "GET" && c.path === "/runs")).toHaveLength(0);
  });

  it("drops a reply for a screen that has since started a run", async () => {
    const list = deferred();
    const h = await mount({ routes: { "GET /runs": () => list.promise } });
    ask(h);
    await start(h);
    await act(async () => list.resolve(reply(200, row({ running: true }))));
    await flush();
    expect(h.streams).toHaveLength(1);
    expect(h.streams[0].closed).toBe(false);
    expect(h.api.sent("POST", "/runs/r9/stream-ticket")).toHaveLength(0);
  });

  it("resumes nothing if the account signed out meanwhile", async () => {
    const list = deferred();
    const h = await mount({ routes: { "GET /runs": () => list.promise, "POST /user/logout": {} } });
    ask(h);
    await waitFor(() => expect(h.api.sent("GET", "/runs")).toHaveLength(1));
    await act(async () => auth.logout());
    await act(async () => list.resolve(reply(200, row({ interrupted: true }))));
    await flush();
    expect(h.api.sent("POST", "/runs/r9/resume")).toHaveLength(0);
    expect(h.streams).toHaveLength(0);
  });
});

// ---------- Stop ----------

describe("Stop", () => {
  const running = async (routes, opts = {}) => {
    const h = await mount({ ...opts, routes });
    await start(h);
    h.send(STARTED, { type: "node_start", node: "profile" });
    return h;
  };
  const stop = async () => {
    click(C.STOP_RUN);
    await act(async () => click(C.STOP_RUN_YES));
  };

  it("asks first, and 'keep going' sends nothing", async () => {
    const h = await running({});
    click(C.STOP_RUN);
    expect(text()).toContain(C.STOP_RUN_CONFIRM);
    expect(text()).not.toContain(C.STOP_RUN_NO_REFUND);
    expect(text()).not.toContain(C.STOP_RUN_OTHERS);
    click(C.STOP_RUN_NO);
    expect(text()).not.toContain(C.STOP_RUN_CONFIRM);
    expect(h.api.sent("POST", "/runs/r1/stop")).toHaveLength(0);
  });

  it("waits for the stream when a worker holds the run", async () => {
    const h = await running({ "POST /runs/r1/stop": { status: "stopping" } });
    await stop();
    expect(text()).toContain(C.STOPPING);
    noButton(C.STOP_RUN);
    h.send({ type: "run_stopped", reason: C.STOP_REASON });
    expect(text()).toContain(C.RUN_STOPPED_ON_REQUEST);
    expect(text()).not.toContain(C.STOPPING);
  });

  it("reconnects to hear it end when the stream had dropped", async () => {
    const h = await running({ "POST /runs/r1/stop": { status: "stopping" } });
    await act(async () => h.streams[0].fail());
    await stop();
    await waitFor(() => expect(h.streams).toHaveLength(2));
    expect(text()).toContain(C.STOPPING);
  });

  it("reads the saved log when no worker held the run", async () => {
    const h = await running({
      "POST /runs/r1/stop": { status: "stopped" },
      "GET /runs/r1/log": { events: [STARTED, { type: "run_stopped", reason: C.STOP_REASON }] },
    });
    await stop();
    await shows(C.RUN_STOPPED_ON_REQUEST);
    expect(h.streams[0].closed).toBe(true);
  });

  it("still says it stopped when that log can't be read", async () => {
    const h = await running({
      "POST /runs/r1/stop": { status: "stopped" },
      "GET /runs/r1/log": reply(500, { detail: "no log" }),
    });
    await stop();
    await shows(C.RUN_STOPPED_ON_REQUEST);
    expect(statusOf("Profile Search")).toBe("stopped");
    expect(h.streams[0].closed).toBe(true);
  });

  it("shows how the run had already ended on a 409", async () => {
    await running({
      "POST /runs/r1/stop": reply(409, { detail: "Run already ended" }),
      "GET /runs/r1/log": { events: [STARTED, { type: "run_done" }] },
    });
    await stop();
    await shows(C.RUN_DONE);
  });

  it("keeps following a run that refused with 409 and is not over", async () => {
    const h = await running({
      "POST /runs/r1/stop": reply(409, { detail: "Saving the approved CV" }),
      "GET /runs/r1/log": { events: [STARTED] },
    });
    await stop();
    await shows("Saving the approved CV");
    expect(h.streams[0].closed).toBe(false);
    noButton(C.STOP_RUN);
  });

  it("gives both reasons when a refused stop can't read the log", async () => {
    await running({
      "POST /runs/r1/stop": reply(409, { detail: "Run is saving" }),
      "GET /runs/r1/log": reply(500, { detail: "log broke" }),
    });
    await stop();
    await shows("Run is saving. log broke");
  });

  it("says why a stop failed and keeps Stop on offer", async () => {
    await running({ "POST /runs/r1/stop": reply(500, { detail: "boom" }) });
    await stop();
    await shows(`${C.STOP_FAILED} boom`);
    expect(button(C.STOP_RUN)).toBeTruthy();
  });

  it("is not offered once the final review is accepted", async () => {
    const h = await mount();
    await start(h);
    h.send(written, finalGate());
    expect(button(C.STOP_RUN)).toBeTruthy();
    h.send({ type: "gate_done", gate: "gate4_document", node: "verifier", decision: "approve" });
    noButton(C.STOP_RUN);
  });

  it("is withdrawn by the accept reply too, when the stream has dropped", async () => {
    const h = await mount({ routes: { "POST /runs/r1/gate": {} } });
    await start(h);
    h.send(written, finalGate());
    await act(async () => h.streams[0].fail());
    click("Approve");
    await waitFor(() => noButton(C.STOP_RUN));
  });

  it("stays offered after a final reject", async () => {
    const h = await mount();
    await start(h);
    h.send(written, finalGate(), { type: "gate_done", gate: "gate4_document", node: "verifier", decision: "reject" });
    expect(button(C.STOP_RUN)).toBeTruthy();
  });

  it("says an unsaved edit stays", async () => {
    await editing();
    click(C.STOP_RUN);
    expect(text()).toContain(C.STOP_RUN_KEEPS_EDIT);
  });

  const open = async (me, mine, mode) => {
    const h = await mount({
      me,
      routes: { "GET /runs": { runs: [{ id: "r9", mode, mine, running: true, outcome: null }] } },
    });
    h.update({ resumeRequest: { id: "r9", mode, mine } });
    await waitFor(() => expect(h.streams).toHaveLength(1));
    click(C.STOP_RUN);
  };

  it("tells a user their live run is not given back", async () => {
    await open(USER, true, "live");
    expect(text()).toContain(C.STOP_RUN_NO_REFUND);
  });

  it("tells the admin it is another account's charged run", async () => {
    await open(ADMIN, false, "live");
    expect(text()).toContain(C.STOP_RUN_OTHERS);
    expect(text()).toContain(C.STOP_RUN_NO_REFUND);
  });

  it("says nothing about a refund for the admin's own run", async () => {
    await open(ADMIN, true, "live");
    expect(text()).not.toContain(C.STOP_RUN_NO_REFUND);
  });
});

// ---------- leaving the account, erased CVs, deleted accounts ----------

describe("leaving the account behind", () => {
  it("closes the stream on log out", async () => {
    const h = await mount({ routes: { "POST /user/logout": {} } });
    const stream = await start(h);
    await act(async () => auth.logout());
    expect(stream.closed).toBe(true);
    expect(text()).toContain("signed out");
  });

  it("closes the stream when a 401 ends the session", async () => {
    const h = await mount();
    const stream = await start(h);
    h.api.on("GET /profile/cv", reply(401, { detail: "expired" }));
    await act(async () => cvApi.reload());
    await shows("signed out");
    expect(stream.closed).toBe(true);
  });

  it("opens no stream from a Start answered after log out", async () => {
    const answer = deferred();
    const h = await mount({ routes: { "POST /runs": () => answer.promise, "POST /user/logout": {} } });
    click("Start run");
    await act(async () => auth.logout());
    await act(async () => answer.resolve(reply(200, { run_id: "r1", cv: CV })));
    await flush();
    expect(h.api.sent("POST", "/runs/r1/stream-ticket")).toHaveLength(0);
    expect(h.streams).toHaveLength(0);
  });
});

describe("a deleted CV", () => {
  const events = [
    STARTED,
    { type: "node_done", node: "document", artifact: { document: { kind: "cv", content: "SECRET DRAFT" } } },
    { type: "node_done", node: "critic", artifact: { critique: { verdict: "revise" } } },
    { type: "run_done", final: { review: { approved: true }, export: { md: "o/x.md", txt: "o/x.txt" } } },
  ];
  const erasedLog = {
    cv_erased_at: "2026-12-23T00:00:00",
    events: [
      STARTED,
      { type: "node_done", node: "document", artifact: { document: null } },
      { type: "node_done", node: "critic", artifact: { critique: null } },
      events[3],
    ],
  };
  const finished = async (routes) => {
    const h = await mount({ routes });
    await start(h);
    h.send(...events);
    expect(text()).toContain("SECRET DRAFT");
    return h;
  };

  it("takes its text off the screen and reads the erased log back", async () => {
    const h = await finished({ "GET /runs/r1/log": erasedLog });
    await act(async () => cvApi.noteDeleted("cv1"));
    expect(text()).not.toContain("SECRET DRAFT");
    await waitFor(() => expect(statusOf("Reviewer")).toBe("ran"));
    expect(text()).toContain(C.CV_TEXT_ERASED);
    expect(h.streams[0].closed).toBe(true);
    expect(button("Download .md")).toBeTruthy();
    noButton("Copy");
  });

  it("drops the text even when the log can't be read", async () => {
    await finished({ "GET /runs/r1/log": reply(500, { detail: "x" }) });
    await act(async () => cvApi.noteDeleted("cv1"));
    expect(text()).not.toContain("SECRET DRAFT");
    expect(text()).toContain(C.RUN_DONE);
  });

  it("leaves a run of another CV alone", async () => {
    const h = await finished({});
    await act(async () => cvApi.noteDeleted("other"));
    expect(text()).toContain("SECRET DRAFT");
    expect(h.api.sent("GET", "/runs/r1/log")).toHaveLength(0);
  });
});

describe("an account the admin deleted", () => {
  const foreign = async () => {
    const h = await mount({
      me: ADMIN,
      routes: { "GET /runs": { runs: [{ id: "r9", mode: "offline", mine: false, running: true, outcome: null }] } },
    });
    h.update({ resumeRequest: { id: "r9", mine: false } });
    await waitFor(() => expect(h.streams).toHaveLength(1));
    return h;
  };
  const request = { id: "r9", mine: false };

  it("closes another account's run", async () => {
    const h = await foreign();
    h.update({ resumeRequest: null, deletedAccounts: 1 });
    expect(h.streams[0].closed).toBe(true);
    expect(button("Start run")).toBeTruthy();
  });

  it("keeps it while an edit of it is unsaved", async () => {
    const h = await foreign();
    h.send(written, finalGate());
    click("Edit the CV");
    typeInto(editor(), "ADMIN EDIT");
    h.update({ resumeRequest: request, deletedAccounts: 1 });
    expect(editor().value).toBe("ADMIN EDIT");
    expect(h.streams[0].closed).toBe(false);
  });

  it("keeps the admin's own run", async () => {
    const h = await mount({ me: ADMIN });
    await start(h);
    h.update({ deletedAccounts: 1 });
    expect(h.streams[0].closed).toBe(false);
    expect(text()).toContain("tailoring:");
  });
});

// ---------- GateScreen on its own ----------

describe("GateScreen", () => {
  const plain = { node: "jd_analysis", artifactNode: "jd_analysis", name: "gate1_requirements", title: "Job review", round: 1 };
  const final = {
    node: "verifier",
    artifactNode: "document",
    name: "gate4_document",
    title: "Final review",
    round: 1,
    changes: [],
  };
  const doc = { document: { kind: "cv", content: DRAFT } };
  const show = (g, props = {}) => {
    const onAnswer = props.onAnswer || vi.fn(async () => {});
    render(<GateScreen gate={g} artifact={g === plain ? {} : doc} evidenceText={{}} {...props} onAnswer={onAnswer} />);
    return onAnswer;
  };

  it.each([
    [0, 2, `${C.GATE_REDOS_LEFT(2)} ${C.GATE_REJECT_NOTE}`],
    [1, 2, C.GATE_REDO_LAST],
    [2, 2, C.GATE_REDO_NONE],
    [null, null, C.GATE_REJECT_NOTE],
  ])("says what Reject will do (used %s of %s)", (revision, maxRevisions, note) => {
    show({ ...plain, revision, maxRevisions });
    expect(text()).toContain(note);
  });

  it.each([
    [1, C.FINAL_REDO_LAST],
    [2, C.FINAL_REDO_NONE],
    [null, C.FINAL_REJECT_NOTE],
  ])("says what a final Reject will do (used %s of 2)", (revision, note) => {
    show({ ...final, revision, maxRevisions: 2 });
    expect(text()).toContain(note);
  });

  it("needs a reason to reject the final draft", async () => {
    const onAnswer = show(final);
    expect(button("Reject").disabled).toBe(true);
    typeInto(feedbackBox(), "shorter");
    await act(async () => click("Reject"));
    expect(onAnswer).toHaveBeenCalledWith("reject", "shorter", {}, { gate: "gate4_document" });
  });

  it("asks before the reject that throws the CV away", async () => {
    const onAnswer = show({ ...final, revision: 2, maxRevisions: 2 });
    typeInto(feedbackBox(), "no");
    click("Reject");
    expect(text()).toContain(C.FINAL_REJECT_ENDS_CONFIRM);
    expect(onAnswer).not.toHaveBeenCalled();
    click(C.FINAL_REJECT_ENDS_NO);
    expect(text()).not.toContain(C.FINAL_REJECT_ENDS_CONFIRM);
    click("Reject");
    await act(async () => click(C.FINAL_REJECT_ENDS_YES));
    expect(onAnswer.mock.calls[0][0]).toBe("reject");
  });

  it("saves only a real change to the CV", () => {
    show(final);
    click("Edit the CV");
    expect(editor().value).toBe(DRAFT);
    const save = button("Save my edits and finish");
    expect(save.disabled).toBe(true);
    typeInto(editor(), `${DRAFT}   `);
    expect(save.disabled).toBe(true);
    typeInto(editor(), "   ");
    expect(save.disabled).toBe(true);
    typeInto(editor(), "new text");
    expect(save.disabled).toBe(false);
    expect(text()).toContain(C.charCount(8, 50000));
  });

  it("asks before Cancel throws changes away", () => {
    show(final);
    click("Edit the CV");
    typeInto(editor(), "new text");
    click("Cancel");
    expect(text()).toContain(C.FINAL_DISCARD_CONFIRM);
    click("Keep editing");
    expect(editor().value).toBe("new text");
    click("Cancel");
    click("Discard");
    expect(editor()).toBeNull();
    click("Edit the CV");
    expect(editor().value).toBe(DRAFT);
  });

  it("cancels an unchanged editor at once", () => {
    show(final);
    click("Edit the CV");
    click("Cancel");
    expect(editor()).toBeNull();
  });

  it("resets to the draft after asking, and keeps the editor open", () => {
    show(final);
    click("Edit the CV");
    expect(button("Reset to the draft").disabled).toBe(true);
    typeInto(editor(), "");
    click("Reset to the draft");
    expect(text()).toContain(C.FINAL_RESET_CONFIRM);
    click("Keep my edits");
    expect(editor().value).toBe("");
    click("Reset to the draft");
    click("Reset");
    expect(editor().value).toBe(DRAFT);
  });

  it("previews the edit as text, never as markup", () => {
    show(final);
    click("Edit the CV");
    typeInto(editor(), "# Name\n- **Skill**: <img src=x onerror=alert(1)>");
    click("Preview");
    expect(text()).toContain(C.FINAL_PREVIEW_NOTE);
    expect(document.querySelector("img")).toBeNull();
    expect(document.querySelector("strong").textContent).toBe("Skill");
    click("Edit");
    expect(editor().value).toContain("# Name");
  });

  it("opens with a restored edit in the editor", () => {
    show(final, { restoredEdit: "kept text" });
    expect(editor().value).toBe("kept text");
  });

  it("uses the demo wording for the edit help and feedback label", () => {
    show(final, { demo: true });
    expect(text()).toContain(C.FEEDBACK_LABEL_DEMO);
    click("Edit the CV");
    expect(text()).toContain(C.FINAL_EDIT_HELP_DEMO);
  });

  it("says a live run's note and edited lines are kept in this account's agent memory", () => {
    show(final);
    expect(text()).toContain(C.FEEDBACK_LABEL_KEPT);
    click("Edit the CV");
    expect(text()).toContain(C.FINAL_EDIT_HELP);
  });

  it("shows the checkers' standing objections, and nothing when there are none", () => {
    show({
      ...final,
      standingVerdict: {
        critique: { items: [{ severity: "major", instruction: "Cut the summary" }] },
        verifier_report: {
          claims: [{ label: "unsupported", claim: "Led 40 people" }],
          do_not_claim_hits: [{ text: "expert", matched_entry: "no expertise claims" }],
        },
      },
    });
    for (const s of [C.STANDING_HEADING, "Cut the summary", "Led 40 people", "no expertise claims"])
      expect(text()).toContain(s);
  });

  it("draws no standing box for an empty verdict", () => {
    show({ ...final, standingVerdict: {} });
    expect(text()).not.toContain(C.STANDING_HEADING);
  });

  it("shows the fact check only on the final review, and says when it is a placeholder", () => {
    show(final, { verifierStub: true });
    expect(text()).toContain(C.FACT_CHECK_PENDING);
  });

  it("shows no fact check on the fit review", () => {
    show({ ...plain, node: "cv_link", artifactNode: "matching", name: "gate3_fit" }, { verifierStub: true });
    expect(text()).not.toContain("Fact check");
    expect(text()).not.toContain(C.FINAL_CHANGES_HEADING);
  });

  it.each([
    [false, C.FINAL_CHANGES_HEADING, C.FINAL_NO_CHANGES, C.FINAL_NOTHING_MATCHED],
    [true, C.FINAL_CHANGES_HEADING_OTHERS, C.FINAL_NO_CHANGES_OTHERS, C.FINAL_NOTHING_MATCHED_OTHERS],
  ])("speaks of the right person's CV (foreign %s)", (foreign, heading, none, unmatched) => {
    show(final, { foreign, matchCounts: { matched: 0, partial: 0, unmatched: 2 } });
    for (const s of [heading, none, unmatched]) expect(text()).toContain(s);
  });

  it("does not warn when some line matched", () => {
    show(final, { matchCounts: { matched: 1, partial: 0, unmatched: 9 } });
    expect(text()).not.toContain(C.FINAL_NOTHING_MATCHED);
  });

  it.each([
    [409, C.GATE_CLOSED],
    [404, C.GATE_GONE],
  ])("retires the form on a %s", async (status, shown) => {
    show(plain, { onAnswer: vi.fn(async () => { throw new ApiError(status, "no"); }) });
    await act(async () => click("Approve"));
    expect(text()).toContain(shown);
    expect(text()).toContain(C.GATE_STATUS_CLOSED);
    noButton("Approve");
    noButton("Reject");
  });

  it.each([
    [0, "cannot reach the backend", C.GATE_UNREACHABLE],
    [500, "boom", "500 boom"],
  ])("keeps the form and the typed note after a %s", async (status, detail, shown) => {
    show(plain, { onAnswer: vi.fn(async () => { throw new ApiError(status, detail); }) });
    typeInto(feedbackBox(), "keep me");
    await act(async () => click("Approve"));
    expect(text()).toContain(shown);
    expect(feedbackBox().value).toBe("keep me");
    expect(button("Approve").disabled).toBe(false);
  });

  it("says an edit was not saved on a 422", async () => {
    show(final, { onAnswer: vi.fn(async () => { throw new ApiError(422, "edited_content: too long"); }) });
    click("Edit the CV");
    typeInto(editor(), "new text");
    await act(async () => click("Save my edits and finish"));
    expect(text()).toContain(`${C.GATE_EDIT_NOT_SAVED} edited_content: too long`);
    expect(editor().value).toBe("new text");
  });

  it("keeps a refused edit on screen to copy", async () => {
    show(final, { onAnswer: vi.fn(async () => { throw new ApiError(409, "no"); }) });
    click("Edit the CV");
    typeInto(editor(), "new text");
    await act(async () => click("Save my edits and finish"));
    expect(text()).toContain(C.GATE_CLOSED_EDIT_KEPT);
    expect(editor().value).toBe("new text");
  });

  it("counts a note only near the server's limit", () => {
    show(plain);
    typeInto(feedbackBox(), "x".repeat(100));
    expect(text()).not.toContain(C.charCount(100, 2000));
    typeInto(feedbackBox(), "x".repeat(1800));
    expect(text()).toContain(C.charCount(1800, 2000));
    expect(feedbackBox().getAttribute("maxlength")).toBe("2000");
  });
});

// ---------- ChangeList ----------

describe("ChangeList", () => {
  const change = (node_id, where, before, after) => ({ node_id, where, before, after });
  const marked = (cls) => [...document.querySelectorAll(`[class*="${cls}"]`)].map((e) => e.textContent);

  it("marks only the words that differ", () => {
    render(<ChangeList changes={[change("a", "Work", "Built data pipelines", "Built ETL pipelines")]} />);
    expect(marked("line-through")).toEqual(["data"]);
    expect(marked("underline")).toEqual(["ETL"]);
  });

  it("names a new and a removed line", () => {
    render(<ChangeList changes={[change("a", "Work", "", "added"), change("b", "Work", "gone", "")]} />);
    expect(text()).toContain("(new line)");
    expect(text()).toContain("(removed)");
  });

  it("shows very long lines whole", () => {
    const before = Array.from({ length: 101 }, (_, i) => `a${i}`).join(" ");
    const after = Array.from({ length: 101 }, (_, i) => `b${i}`).join(" ");
    render(<ChangeList changes={[change("a", "Work", before, after)]} />);
    expect(marked("line-through")).toEqual([]);
    expect(text()).toContain(before);
    expect(text()).toContain(after);
  });

  it("groups by section and entry, each heading once", () => {
    render(
      <ChangeList
        changes={[
          change("a", "Experience › Acme", "1", "2"),
          change("b", "Skills", "3", "4"),
          change("c", "Experience › Acme", "5", "6"),
        ]}
      />
    );
    expect(screen.getAllByText("Experience")).toHaveLength(1);
    expect(screen.getAllByText("Acme")).toHaveLength(1);
    expect(screen.getAllByText("Skills")).toHaveLength(1);
  });

  it("offers no records toggle for a change that cites none", () => {
    render(<ChangeList changes={[change("a", "Work", "x", "y")]} />);
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("RunLog on a reject past the redo budget", () => {
  const done = (extra) => [{ type: "gate_done", gate: "gate1_jd", decision: "reject", ...extra }];

  it("says nothing was redone", () => {
    render(<RunLog events={done({ honoured: false, feedback: "shorter" })} />);
    expect(screen.getByText(/: "shorter" · no redos left, so nothing was redone/)).toBeTruthy();
  });

  it("says nothing extra when honoured or unknown", () => {
    render(<><RunLog events={done({ honoured: true })} /><RunLog events={done({})} /></>);
    expect(screen.queryByText(/no redos left/)).toBeNull();
  });
});
