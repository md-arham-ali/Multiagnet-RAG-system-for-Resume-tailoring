// RunsView, RunLog, FinalOutput, StatePanel, AgentNode and ErrorDetails.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { mockApi, reply } from "./helpers.js";
import { AuthProvider, useAuth, accountKey } from "../src/AuthContext.jsx";
import { CvProvider, useCv } from "../src/CvContext.jsx";
import { setToken } from "../src/api.js";
import RunsView from "../src/components/RunsView.jsx";
import RunLog from "../src/components/RunLog.jsx";
import FinalOutput, { extractFinalArtifacts } from "../src/components/FinalOutput.jsx";
import StatePanel, { renderArtifact } from "../src/components/StatePanel.jsx";
import AgentNode from "../src/components/AgentNode.jsx";
import ErrorDetails from "../src/components/ErrorDetails.jsx";
import * as C from "../src/copy.js";

const USER = { identifier: "ali", role: "user", profile_id: "p1", runs_remaining: 3 };
const ADMIN = { identifier: "root", role: "admin", profile_id: "admin", runs_remaining: null };

const text = () => document.body.textContent;
const shows = (s) => waitFor(() => expect(text()).toContain(s));
const button = (name) => screen.getByRole("button", { name });
const noButton = (name) => expect(screen.queryByRole("button", { name })).toBeNull();
const click = (name) => fireEvent.click(button(name));

let saved; // file names handed to the browser as downloads
beforeEach(() => {
  saved = [];
  URL.createObjectURL = vi.fn(() => "blob:x");
  URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function () {
    saved.push(this.download);
  });
});
afterEach(() => {
  delete URL.createObjectURL;
  delete URL.revokeObjectURL;
  delete navigator.clipboard;
});

// ---------- the run list ----------

let cvApi;
function CvProbe() {
  cvApi = useCv();
  return null;
}
function Signed({ children }) {
  const { identity } = useAuth();
  if (!identity) return null;
  return (
    <CvProvider key={accountKey(identity)}>
      <CvProbe />
      {children}
    </CvProvider>
  );
}

const row = (extra = {}) => ({
  id: "r1",
  started: "2026-12-01T10:20:30",
  mode: "offline",
  mine: true,
  job_description: "Data engineer",
  outcome: "done",
  completed: true,
  ...extra,
});
const openRow = (extra) => row({ outcome: null, completed: false, running: true, ...extra });
const started = { type: "run_started", cv: { id: "cv1", filename: "me.pdf" }, ts: "2026-12-01T10:20:30" };
const written = { type: "node_done", node: "document", artifact: { document: { kind: "cv", content: "SECRET DRAFT" } } };

async function mount({ me = USER, rows = [row()], log = { id: "r1", events: [started] }, routes = {}, props = {} } = {}) {
  localStorage.setItem("agentic.token", "tok");
  const api = mockApi({
    "GET /auth/me": me,
    "GET /profile/cv": { cv: { id: "cv1", filename: "me.pdf" } },
    "GET /runs": { runs: rows },
    "GET /runs/r1/log": log,
    ...routes,
  });
  const onResume = vi.fn();
  const tree = (p) => (
    <AuthProvider>
      <Signed>
        <RunsView active onResume={onResume} {...props} {...p} />
      </Signed>
    </AuthProvider>
  );
  const view = render(tree({}));
  await shows("outcome");
  return {
    api,
    onResume,
    update: (p) => view.rerender(tree(p)),
    logReads: () => api.sent("GET", "/runs/r1/log").length,
    listReads: () => api.sent("GET", "/runs").length,
  };
}

async function openLog() {
  await act(async () => fireEvent.click(screen.getByText("r1").closest("button")));
  await shows("full event trail");
}

describe("runOutcome", () => {
  it.each([
    [{ interrupted: true, lost: true }, C.RUNS_INTERRUPTED, "warn"],
    [{ lost: true, outcome: null }, C.RUNS_LOST, "warn"],
    [{ completed: true }, "complete", "ok"],
    [{ outcome: "done" }, "complete", "ok"],
    [{ outcome: "error" }, C.RUNS_FAILED, "bad"],
    [{ outcome: null, running: true }, C.RUNS_IN_PROGRESS, "warn"],
    [{ outcome: null, running: false }, C.RUNS_ENDED_UNEXPECTEDLY, "warn"],
    [{ outcome: null }, C.RUNS_UNFINISHED, "warn"],
    [{ outcome: "stopped" }, "stopped", "bad"],
    [{}, "stopped", "bad"],
  ])("reads %j", (summary, shown, tone) => {
    expect(C.runOutcome(summary)).toEqual({ text: shown, tone });
  });
});

describe("Runs", () => {
  it("lists runs with their CV, and tags another account's", async () => {
    await mount({ me: ADMIN, rows: [row({ mine: false, cv: { filename: "them.pdf" } })] });
    expect(text()).toContain("2026-12-01 10:20");
    expect(text()).toContain("them.pdf");
    expect(text()).toContain(C.RUNS_OTHER_TAG);
  });

  it("says when there are none", async () => {
    await mount({ rows: [] });
    expect(text()).toContain("no runs yet");
  });

  it("shows a failed list load and retries it", async () => {
    let broken = true;
    localStorage.setItem("agentic.token", "tok");
    mockApi({
      "GET /auth/me": USER,
      "GET /profile/cv": { cv: null },
      "GET /runs": () => (broken ? reply(500, { detail: "db down" }) : { runs: [row()] }),
    });
    render(
      <AuthProvider>
        <Signed>
          <RunsView active />
        </Signed>
      </AuthProvider>
    );
    await shows("could not load runs");
    broken = false;
    click("try again");
    await shows("Data engineer");
  });

  it("shows a failed log read and retries it", async () => {
    let broken = true;
    await mount({
      routes: { "GET /runs/r1/log": () => (broken ? reply(500, { detail: "x" }) : { id: "r1", events: [started] }) },
    });
    fireEvent.click(screen.getByText("r1").closest("button"));
    await shows("could not open run r1");
    broken = false;
    click("try again");
    await shows("full event trail");
  });

  it("opens a run's trail and closes it", async () => {
    await mount();
    await openLog();
    expect(text()).toContain("run started — tailoring me.pdf");
    click("close ✕");
    expect(text()).not.toContain("full event trail");
  });

  it("offers Resume for an interrupted run, and hands it to Pipeline", async () => {
    const h = await mount({ rows: [openRow({ interrupted: true, running: false, mode: "live" })] });
    await openLog();
    expect(text()).toContain(C.RUNS_INTERRUPTED_HELP);
    click("Resume");
    expect(h.onResume).toHaveBeenCalledWith("r1", "live", true);
    expect(button(C.STOP_RUN)).toBeTruthy();
  });

  it("offers to open a run the server still holds, with a note on another account's", async () => {
    const h = await mount({ me: ADMIN, rows: [openRow({ mine: false })] });
    await openLog();
    expect(text()).toContain(C.RUNS_OPEN_HELP);
    expect(text()).toContain(C.RUNS_ADMIN_NOTE);
    click(C.RUNS_OPEN);
    expect(h.onResume).toHaveBeenCalledWith("r1", "offline", false);
  });

  it.each([
    ["lost", openRow({ lost: true, running: false })],
    ["ended unexpectedly", openRow({ running: false })],
  ])("offers only Stop for a %s run", async (_n, summary) => {
    await mount({ rows: [summary] });
    await openLog();
    noButton("Resume");
    noButton(C.RUNS_OPEN);
    expect(button(C.STOP_RUN)).toBeTruthy();
  });

  it.each([
    ["a finished row", row()],
    ["a stale open row whose log has ended", openRow()],
  ])("offers neither for %s", async (_n, summary) => {
    await mount({ rows: [summary], log: { id: "r1", events: [started, { type: "run_done" }] } });
    await openLog();
    noButton(C.RUNS_OPEN);
    noButton(C.STOP_RUN);
  });

  const stop = async () => {
    click(C.STOP_RUN);
    await act(async () => click(C.STOP_RUN_YES));
  };

  it("stops a run and re-reads both the list and the log", async () => {
    const h = await mount({ rows: [openRow()], routes: { "POST /runs/r1/stop": { status: "stopped" } } });
    await openLog();
    await stop();
    await waitFor(() => expect([h.logReads(), h.listReads()]).toEqual([2, 2]));
    expect(h.api.sent("POST", "/runs/r1/stop")).toHaveLength(1);
    expect(text()).not.toContain(C.RUNS_STOP_HELD);
  });

  it("says a held run is still ending", async () => {
    await mount({ rows: [openRow()], routes: { "POST /runs/r1/stop": { status: "stopping" } } });
    await openLog();
    await stop();
    await shows(C.RUNS_STOP_HELD);
  });

  it("only re-reads on a 409", async () => {
    const h = await mount({ rows: [openRow()], routes: { "POST /runs/r1/stop": reply(409, { detail: "ended" }) } });
    await openLog();
    await stop();
    await waitFor(() => expect(h.logReads()).toBe(2));
    expect(text()).not.toContain(C.STOP_FAILED);
  });

  it("shows why a stop failed", async () => {
    await mount({ rows: [openRow()], routes: { "POST /runs/r1/stop": reply(500, { detail: "boom" }) } });
    await openLog();
    await stop();
    await shows(`${C.STOP_FAILED} boom`);
  });

  it("sends nothing when the stop is declined", async () => {
    const h = await mount({ rows: [openRow()] });
    await openLog();
    click(C.STOP_RUN);
    click(C.STOP_RUN_NO);
    expect(text()).not.toContain(C.STOP_RUN_CONFIRM);
    expect(h.api.sent("POST", "/runs/r1/stop")).toHaveLength(0);
  });

  it.each([
    ["a user's own live run", USER, true, "live", false, true],
    ["a demo run", USER, true, "offline", false, false],
    ["the admin's own live run", ADMIN, true, "live", false, false],
    ["another account's live run", ADMIN, false, "live", true, true],
  ])("words the confirm for %s", async (_n, me, mine, mode, others, noRefund) => {
    await mount({ me, rows: [openRow({ mine, mode })] });
    await openLog();
    click(C.STOP_RUN);
    expect(text()).toContain(C.STOP_RUN_CONFIRM);
    expect(text().includes(C.STOP_RUN_OTHERS)).toBe(others);
    expect(text().includes(C.STOP_RUN_NO_REFUND)).toBe(noRefund);
  });

  const exported = {
    id: "r1",
    events: [started, written, { type: "run_done", final: { review: { approved: true }, export: { md: "o/a.md", txt: "o/a.txt" } } }],
  };
  const deleteSaved = async () => {
    click(C.FINAL_DELETE_SAVED);
    await act(async () => click("Delete"));
  };

  it.each([
    ["204", reply(204)],
    ["404 (already gone)", reply(404, { detail: "none" })],
  ])("deletes a saved copy and re-reads the list: %s", async (_n, answer) => {
    const h = await mount({
      rows: [row({ saved: true })],
      log: exported,
      routes: { "DELETE /runs/r1/document": answer },
    });
    await openLog();
    h.api.on("GET /runs", { runs: [row({ saved: false })] });
    await deleteSaved();
    await shows(C.FINAL_APPROVED_DELETED);
    noButton("Download .md");
    expect(text()).toContain(C.FINAL_DELETED);
  });

  it("shows why a delete of the saved copy failed", async () => {
    await mount({
      rows: [row({ saved: true })],
      log: exported,
      routes: { "DELETE /runs/r1/document": reply(500, { detail: "disk" }) },
    });
    await openLog();
    await deleteSaved();
    await shows(C.finalDeleteFailed("disk"));
    expect(button("Download .md")).toBeTruthy();
  });
});

describe("Runs after a CV is deleted", () => {
  const events = [started, written, { type: "run_done" }];
  const full = { id: "r1", cv: { id: "cv1" }, events };
  const erased = { id: "r1", cv: { id: "cv1" }, cv_erased_at: "now", events: [started, { type: "run_done" }] };
  const serving = (first) => {
    let reads = 0;
    return () => (reads++ === 0 ? first : erased);
  };

  it("reads an own open log again, once", async () => {
    const h = await mount({ routes: { "GET /runs/r1/log": serving(full) } });
    await openLog();
    expect(text()).toContain("SECRET DRAFT");
    await act(async () => cvApi.noteDeleted("cv1"));
    await waitFor(() => expect(h.logReads()).toBe(2));
    await shows("full event trail");
    expect(text()).not.toContain("SECRET DRAFT");
  });

  it("ignores a delete of some other CV", async () => {
    const h = await mount({ log: full });
    await openLog();
    await act(async () => cvApi.noteDeleted("other"));
    expect(h.logReads()).toBe(1);
  });

  it("notices a delete made elsewhere when the list comes back", async () => {
    const h = await mount({ routes: { "GET /runs/r1/log": serving(full) } });
    await openLog();
    h.api.on("GET /runs", { runs: [row({ cv_erased_at: "now" })] });
    h.update({ active: false });
    h.update({ active: true });
    await waitFor(() => expect(h.logReads()).toBe(2));
    await shows("full event trail");
    expect(text()).not.toContain("SECRET DRAFT");
    expect(h.logReads()).toBe(2);
  });

  it("closes another account's log without reading it again", async () => {
    const h = await mount({ me: ADMIN, rows: [row({ mine: false })], log: full });
    await openLog();
    await act(async () => cvApi.noteDeleted("cv1"));
    expect(h.logReads()).toBe(1);
    h.api.on("GET /runs", { runs: [row({ mine: false, cv_erased_at: "now" })] });
    h.update({ active: false });
    h.update({ active: true });
    await shows(C.RUNS_ERASED_CLOSED);
    expect(text()).not.toContain("SECRET DRAFT");
    expect(h.logReads()).toBe(1);
  });
});

describe("Runs after an account is deleted", () => {
  const log = { id: "r1", events: [started, written, { type: "run_done" }] };

  it("closes another account's log and re-reads the list", async () => {
    const h = await mount({ me: ADMIN, rows: [row({ mine: false })], log });
    await openLog();
    await act(async () => h.update({ deletedAccounts: 1 }));
    expect(text()).toContain(C.RUNS_GONE_CLOSED);
    expect(text()).not.toContain("SECRET DRAFT");
    await waitFor(() => expect(h.listReads()).toBe(2));
  });

  it("keeps the admin's own log", async () => {
    const h = await mount({ me: ADMIN, log });
    await openLog();
    await act(async () => h.update({ deletedAccounts: 1 }));
    expect(text()).toContain("SECRET DRAFT");
    expect(text()).not.toContain(C.RUNS_GONE_CLOSED);
    await waitFor(() => expect(h.listReads()).toBe(2));
  });
});

// ---------- RunLog ----------

describe("RunLog", () => {
  const wait = { type: "gate_wait", gate: "gate1_requirements", node: "jd_analysis", title: "Job review" };

  it("lists newest first and numbers a reopened review", () => {
    render(<RunLog events={[wait, { type: "gate_done", decision: "reject", feedback: "again" }, wait]} />);
    const t = text();
    expect(t.indexOf("round 2, redone version")).toBeLessThan(t.indexOf("you rejected"));
    expect(t.indexOf("you rejected")).toBeLessThan(t.lastIndexOf("paused — job review"));
    expect(t.split("round 2").length).toBe(2);
    expect(t).toContain('you rejected: "again"');
  });

  it("does not call another account's answers or edits yours", () => {
    render(
      <RunLog
        foreign
        events={[{ type: "gate_done", decision: "edit", gap_answers: { a: "1", b: "2" } }, { type: "document_edited" }]}
      />
    );
    expect(text()).toContain("approved with a note · answered 2 questions");
    expect(text()).toContain("an edited CV replaced the draft");
    expect(text()).not.toContain("you");
  });

  it.each([
    [{ type: "gate_done", decision: "edit", edited: true }, "you edited the CV"],
    [{ type: "run_started", sample: true }, "run started — tailoring the sample CV (not yours)"],
    [{ type: "run_done", final: { review: { approved: true } } }, "run complete · CV saved"],
    [{ type: "run_done", final: { review: { approved: false } } }, "last draft not approved, not saved"],
    [{ type: "run_stopped", reason: C.STOP_REASON }, C.RUN_STOPPED_ON_REQUEST],
    [{ type: "run_stopped" }, "run stopped — no reason given"],
    [{ type: "mystery" }, "mystery"],
  ])("words %j", (ev, shown) => {
    render(<RunLog events={[ev]} />);
    expect(text()).toContain(shown);
  });

  it("folds a raw error away, and omits it when there is a plain sentence", () => {
    render(<RunLog events={[{ type: "run_error", error: "RawOld: k" }, { type: "run_error", message: "Plain.", error: "RawNew: k" }]} />);
    expect(text()).toContain("run failed — Plain.");
    expect(text()).not.toContain("RawNew");
    const [fold] = document.querySelectorAll("details");
    expect(fold.open).toBe(false);
    expect(fold.textContent).toContain("RawOld");
  });

  it("survives no events", () => {
    render(<RunLog events={undefined} />);
    expect(text()).toContain("no activity yet");
  });
});

// ---------- FinalOutput ----------

describe("extractFinalArtifacts", () => {
  it("prefers your edit over the writer's draft and drops its stub mark", () => {
    const edited = { document: { content: "mine" } };
    const out = extractFinalArtifacts([{ ...written, stub: true }, { type: "document_edited", artifact: edited }, { type: "run_done", final: { review: {} } }]);
    expect(out.document).toBe(edited);
    expect(out.stub).toBe(false);
    expect(out.outcome).toBe("done");
  });

  it("keeps a CV saved before a later failure", () => {
    const final = { export: { md: "a.md" } };
    expect(extractFinalArtifacts([{ type: "run_error", final }])).toMatchObject({ final, outcome: "error" });
  });

  it("reads a stopped and an unfinished trail", () => {
    expect(extractFinalArtifacts([{ type: "run_stopped" }]).outcome).toBe("stopped");
    expect(extractFinalArtifacts(undefined).outcome).toBeNull();
  });
});

describe("FinalOutput", () => {
  const doc = { document: { kind: "cv", content: "THE CV TEXT", unsupported_flags: ["unbacked claim"] } };
  const approved = { review: { approved: true }, export: { md: "own/2026_cv.md", txt: "own/2026_cv.txt" } };
  const show = (props) => render(<FinalOutput document={doc} runId="r1" {...props} />);

  it("renders nothing without a draft", () => {
    const { container } = render(<FinalOutput />);
    expect(container.textContent).toBe("");
  });

  it("shows an approved, saved CV", () => {
    show({ final: approved });
    expect(text()).toContain(C.FINAL_APPROVED);
    expect(text()).toContain(C.finalSavedAs("2026_cv"));
    expect(text()).toContain("THE CV TEXT");
    expect(text()).toContain("unbacked claim");
    expect(button("Download .md")).toBeTruthy();
    expect(button("Download .txt")).toBeTruthy();
    noButton(C.FINAL_DELETE_SAVED);
  });

  it("downloads the server's copy with the credential, under its own name", async () => {
    setToken("tok");
    const api = mockApi({ "GET /runs/r1/document": "file" });
    show({ final: approved });
    await act(async () => click("Download .txt"));
    await waitFor(() => expect(saved).toEqual(["2026_cv.txt"]));
    expect(api.calls[0].full).toBe("/runs/r1/document?fmt=txt");
    expect(api.calls[0].auth).toBe("Bearer tok");
  });

  it.each([403, 503])("saves nothing when the download is refused with %s", async (status) => {
    mockApi({ "GET /runs/r1/document": reply(status, { detail: "not recorded" }) });
    show({ final: approved });
    await act(async () => click("Download .md"));
    await shows(C.finalDownloadRefused("not recorded"));
    expect(saved).toEqual([]);
  });

  it("saves this page's copy when the server's fails otherwise, and says so", async () => {
    mockApi({ "GET /runs/r1/document": reply(500, { detail: "disk" }) });
    show({ final: approved });
    await act(async () => click("Download .md"));
    await shows(C.finalDownloadFallback("disk"));
    expect(saved).toEqual(["2026_cv.md"]);
  });

  it("saves the page's text when nothing was exported", async () => {
    show({});
    await act(async () => click("Download"));
    expect(saved).toEqual(["cv.txt"]);
  });

  it("copies the text", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    show({});
    await act(async () => click("Copy"));
    expect(writeText).toHaveBeenCalledWith("THE CV TEXT");
    expect(button("copied ✓")).toBeTruthy();
  });

  it.each([
    ["saved is false", { saved: false, final: approved }],
    ["the log marks the export deleted", { final: { review: { approved: true }, export_deleted_at: "now" } }],
  ])("says the saved copy was deleted when %s", (_n, props) => {
    show(props);
    expect(text()).toContain(C.FINAL_APPROVED_DELETED);
    expect(text()).toContain(C.FINAL_DELETED);
    noButton("Download .md");
    expect(button("Download")).toBeTruthy();
  });

  it.each([
    [false, C.FINAL_NOT_APPROVED],
    [true, C.FINAL_NOT_APPROVED_OTHERS],
  ])("never calls a rejected draft the final output (foreign %s)", (foreign, shown) => {
    show({ final: { review: { approved: false } }, outcome: "done", foreign });
    expect(text()).toContain(shown);
    expect(text()).toContain(C.FINAL_LABEL_NOT_APPROVED);
    expect(text()).not.toContain("final output");
  });

  it("words an approval with edits for another account", () => {
    show({ final: { review: { approved: true, edited: true } }, foreign: true });
    expect(text()).toContain(C.FINAL_APPROVED_EDITED_OTHERS);
  });

  it.each(["stopped", "error"])("labels the draft of a run that %s as unsaved", (outcome) => {
    show({ outcome });
    expect(text()).toContain(C.FINAL_LABEL_EARLY);
    expect(text()).toContain(C.FINAL_ENDED_EARLY);
    expect(text()).not.toContain("final output");
  });

  it("does not call a run with a saved CV ended early", () => {
    show({ outcome: "error", final: approved });
    expect(text()).not.toContain(C.FINAL_ENDED_EARLY);
  });

  it("offers no text for an erased run, but keeps its saved copy", () => {
    show({ erased: true, final: approved, onDeleteSaved: vi.fn() });
    expect(text()).toContain(C.CV_TEXT_ERASED);
    expect(text()).not.toContain("THE CV TEXT");
    expect(text()).not.toContain("unbacked claim");
    noButton("Copy");
    expect(button("Download .md")).toBeTruthy();
    click(C.FINAL_DELETE_SAVED);
    expect(text()).toContain(C.FINAL_DELETE_CONFIRM_ERASED);
  });

  it("offers nothing to download for an erased run that saved nothing", () => {
    show({ erased: true, final: { review: { approved: false } } });
    expect(text()).toContain(C.FINAL_NOT_APPROVED_ERASED);
    expect(text()).not.toContain(C.FINAL_NOT_APPROVED);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("saves nothing when an erased run's download fails", async () => {
    mockApi({ "GET /runs/r1/document": reply(500, { detail: "disk" }) });
    show({ erased: true, final: approved });
    await act(async () => click("Download .md"));
    await shows(C.finalDownloadFailed("disk"));
    expect(saved).toEqual([]);
  });

  it.each([
    [false, false, C.FINAL_DELETE_CONFIRM],
    [true, false, C.FINAL_DELETE_CONFIRM_OTHERS],
    [true, true, C.FINAL_DELETE_CONFIRM_ERASED_OTHERS],
  ])("asks before deleting (foreign %s, erased %s), and Keep deletes nothing", (foreign, erased, shown) => {
    const onDeleteSaved = vi.fn();
    show({ final: approved, foreign, erased, onDeleteSaved });
    click(C.FINAL_DELETE_SAVED);
    expect(text()).toContain(shown);
    click("Keep");
    expect(text()).not.toContain(shown);
    expect(onDeleteSaved).not.toHaveBeenCalled();
  });
});

// ---------- StatePanel, AgentNode, ErrorDetails ----------

describe("StatePanel", () => {
  const artifacts = {
    jd_analysis: { requirements: { role_title: "Data Engineer" } },
    profile_enrich: { evidence: [] },
    cv_link: { line_links: [{ node_id: "exp.0", status: "unmatched", text: "SECRET LINE" }] },
    document: { document: { kind: "cv", content: "SECRET DRAFT" } },
    critic: { critique: { verdict: "pass" } },
    verifier: { verifier_report: { status: "pass" } },
  };

  it("waits for the first result", () => {
    render(<StatePanel artifacts={{}} />);
    expect(text()).toContain("Run state appears here");
  });

  it("marks placeholders and opens a card's detail", () => {
    const open = vi.fn();
    render(<StatePanel artifacts={{ jd_analysis: artifacts.jd_analysis }} stubs={{ jd_analysis: true }} onOpenDetail={open} />);
    expect(text()).toContain(C.STUB_NOTE);
    click("detail →");
    expect(open).toHaveBeenCalledWith("jd_analysis");
  });

  it("shows nothing the CV steps wrote once it is erased", () => {
    render(<StatePanel artifacts={artifacts} erased />);
    expect(text().split(C.CV_TEXT_ERASED).length - 1).toBe(4);
    expect(text()).not.toContain("SECRET DRAFT");
    expect(text()).not.toContain("all claims check out");
    expect(text()).toContain("Data Engineer");
  });

  it("does not say 'your' on another account's cards", () => {
    render(<StatePanel artifacts={artifacts} foreign />);
    expect(text()).toContain("Their CV, checked against the profile");
    expect(text()).toContain("Answers added to that account's entries");
    expect(text()).not.toContain("your entries");
  });

  it("lists the CV's lines only in the detail drawer", () => {
    const { rerender } = render(<div>{renderArtifact("cv_link", artifacts.cv_link)}</div>);
    expect(text()).not.toContain("SECRET LINE");
    rerender(<div>{renderArtifact("cv_link", artifacts.cv_link, { detail: true })}</div>);
    expect(text()).toContain("SECRET LINE");
    expect(text()).toContain("not found");
  });
});

describe("AgentNode and ErrorDetails", () => {
  it.each([
    ["ran", "ran"],
    ["stopped", "stopped"],
    ["failed", "failed"],
    ["nonsense", "idle"],
  ])("labels the %s status", (status, label) => {
    render(<AgentNode title="Writer" status={status} />);
    expect(screen.getByRole("button").lastChild.textContent).toBe(label);
  });

  it("does not pulse once a run is over", () => {
    render(<AgentNode title="Writer" status="stopped" />);
    expect(document.querySelector(".animate-pulse")).toBeNull();
  });

  it("keeps the raw error closed, with its caution", () => {
    render(<ErrorDetails text="Boom: x" />);
    expect(document.querySelector("details").open).toBe(false);
    expect(text()).toContain(C.RUN_ERROR_DETAILS_NOTE);
    expect(document.querySelector("pre").textContent).toBe("Boom: x");
  });
});
