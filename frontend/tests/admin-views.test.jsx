// Sidebar, Build Profile, evidence search, Knowledge Base, the boot error card
// and the per-panel error boundary.
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, act, waitFor, within } from "@testing-library/react";

import Sidebar from "../src/components/Sidebar.jsx";
import BuildProfile from "../src/components/BuildProfile.jsx";
import SearchPanel from "../src/components/SearchPanel.jsx";
import KnowledgeBase from "../src/components/KnowledgeBase.jsx";
import BackendError from "../src/components/BackendError.jsx";
import ErrorBoundary from "../src/components/ErrorBoundary.jsx";
import * as copy from "../src/copy.js";
import { mockApi, reply, deferred } from "./helpers.js";

// BuildProfile only reads who is signed in.
const auth = vi.hoisted(() => ({ identity: null }));
vi.mock("../src/AuthContext.jsx", () => ({ useAuth: () => auth }));

const USER = { role: "user", identifier: "dana", profile_id: "p-me" };
const ADMIN = { role: "admin", identifier: "root", profile_id: "p-__admin__" };

beforeEach(() => {
  auth.identity = USER;
});

const click = (el) => fireEvent.click(el);
const button = (name) => screen.getByRole("button", { name });
const maybeButton = (name) => screen.queryByRole("button", { name });
const type = (el, value) => fireEvent.change(el, { target: { value } });
// Runs `fn` (settling a held reply) and lets the whole reply chain finish.
const settle = (fn) =>
  act(async () => {
    fn();
    await new Promise((done) => setTimeout(done, 0));
  });

// --- sidebar -----------------------------------------------------------------

describe("Sidebar", () => {
  const show = (props = {}) =>
    render(<Sidebar view="pipeline" onNavigate={() => {}} isAdmin={false} {...props} />);

  it("offers Admin, with its badge, to an admin only", () => {
    mockApi({ "GET /health": { ok: true } });
    const view = show({ waiting: 3 });
    expect(maybeButton(/^Admin/)).toBe(null);
    expect(screen.queryByTitle("3 waiting")).toBe(null);
    view.rerender(<Sidebar view="pipeline" onNavigate={() => {}} isAdmin waiting={3} />);
    expect(screen.getByTitle("3 waiting").textContent).toBe("3");
    view.rerender(<Sidebar view="pipeline" onNavigate={() => {}} isAdmin waiting={0} />);
    expect(screen.queryByTitle("0 waiting")).toBe(null);
    expect(button("Admin")).toBeTruthy();
  });

  it("navigates by view id", () => {
    mockApi({ "GET /health": { ok: true } });
    const onNavigate = vi.fn();
    show({ onNavigate, isAdmin: true });
    click(button("Build Profile"));
    click(button("Admin"));
    expect(onNavigate.mock.calls).toEqual([["build"], ["admin"]]);
  });

  it("follows the backend going down and coming back, every 15 seconds", async () => {
    vi.useFakeTimers();
    let up = true;
    mockApi({ "GET /health": () => (up ? { ok: true } : reply(500, { detail: "down" })) });
    show();
    const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    await tick(0);
    expect(screen.getByText("backend connected")).toBeTruthy();
    up = false;
    await tick(15000);
    expect(screen.getByText("backend offline")).toBeTruthy();
    up = true;
    await tick(15000);
    expect(screen.getByText("backend connected")).toBeTruthy();
  });
});

// --- build profile -----------------------------------------------------------

describe("BuildProfile", () => {
  const achievement = (over = {}) => ({
    id: "e1", owner: "p-me", section: "achievements",
    record: { title: "Won a prize", impact: "More users", date: "2025" }, ...over,
  });

  const serve = (entries = [], routes = {}) => mockApi({ "GET /profile/entries": { entries }, ...routes });

  const show = (props = {}) => {
    const view = render(<BuildProfile active {...props} />);
    return { ...view, update: (next) => view.rerender(<BuildProfile active {...props} {...next} />) };
  };

  const box = () => screen.getByRole("textbox");
  const answer = (text) => {
    type(box(), text);
    fireEvent.keyDown(box(), { key: "Enter" });
  };
  const fillProject = () => {
    answer("Agentic");
    answer("CV tailoring");
    answer("React, SQL , ,");
    answer("Faster");
    answer("testing");
  };
  // The saved row holding `title`.
  const row = (title) => within(screen.getByText(title).parentElement);

  it("words the page for a user and for an admin", async () => {
    serve([achievement()]);
    const view = show();
    await screen.findByText("Won a prize");
    expect(screen.getByText(copy.BUILD_PROFILE_HELP)).toBeTruthy();
    expect(view.container.textContent).toContain(`${copy.BUILD_PROFILE_COUNT} 1`);
    expect(view.container.textContent).toContain(copy.BUILD_PROFILE_SAVED);
    view.unmount();
    auth.identity = ADMIN;
    serve([achievement()]);
    const admin = show();
    await screen.findByText("Won a prize");
    expect(screen.getByText(copy.BUILD_PROFILE_HELP_ADMIN)).toBeTruthy();
    expect(admin.container.textContent).toContain(`${copy.BUILD_PROFILE_COUNT_ADMIN} 1`);
    expect(admin.container.textContent).toContain(copy.BUILD_PROFILE_SAVED_ADMIN);
  });

  it("saves a new entry, splitting comma lists", async () => {
    const api = serve([], {
      "POST /profile/entries": (call) => ({ id: "n1", owner: "p-me", ...call.body }),
    });
    show();
    fillProject();
    click(button("Save entry"));
    await waitFor(() => expect(api.sent("POST", "/profile/entries")).toHaveLength(1));
    expect(api.sent("POST", "/profile/entries")[0].body).toEqual({
      section: "projects",
      record: {
        title: "Agentic", problem: "CV tailoring", tools: ["React", "SQL"],
        outcome: "Faster", skills_demonstrated: ["testing"],
      },
    });
    // The entry is listed and the form starts over.
    expect(await screen.findByRole("button", { name: "edit" })).toBeTruthy();
    expect(maybeButton("Save entry")).toBe(null);
  });

  it("lets an answer be changed before saving", () => {
    serve();
    show();
    answer("Agentik");
    click(button("Agentik"));
    expect(box().value).toBe("Agentik");
    answer("Agentic");
    expect(button("Agentic")).toBeTruthy();
    expect(maybeButton("Agentik")).toBe(null);
    expect(screen.getByText("What problem did it solve?")).toBeTruthy();
  });

  it("updates a saved entry in place with PUT", async () => {
    const api = serve([achievement()], {
      "PUT /profile/entries/e1": (call) => achievement({ record: call.body.record }),
    });
    show();
    await screen.findByText("Won a prize");
    click(button("edit"));
    click(button("Won a prize"));
    answer("Won two prizes");
    click(button("Update entry"));
    // The listed row takes the server's copy.
    await waitFor(() => expect(screen.queryByText("Won a prize")).toBe(null));
    expect(maybeButton("Update entry")).toBe(null);
    expect(api.sent("PUT", "/profile/entries/e1")[0].body).toEqual({
      section: "achievements",
      record: { title: "Won two prizes", impact: "More users", date: "2025" },
    });
    expect(screen.getByText("Won two prizes")).toBeTruthy();
    expect(api.sent("POST", "/profile/entries")).toHaveLength(0);
  });

  it.each([
    [403, "Not your entry", copy.BUILD_PROFILE_NOT_YOURS],
    // The server's own sentence, without the status (findByText matches it whole).
    [409, "This account is being deleted.", "This account is being deleted."],
  ])("keeps the answers when a save is refused with %i", async (status, detail, sentence) => {
    serve([], { "POST /profile/entries": reply(status, { detail }) });
    show();
    fillProject();
    click(button("Save entry"));
    expect(await screen.findByText(sentence)).toBeTruthy();
    expect(button("Agentic")).toBeTruthy();
    expect(button("Save entry").disabled).toBe(false);
  });

  it("offers to add an entry again when it was deleted while open", async () => {
    const api = serve([achievement()], {
      "PUT /profile/entries/e1": reply(404, { detail: "Unknown entry" }),
      "POST /profile/entries": (call) => ({ id: "e2", owner: "p-me", ...call.body }),
    });
    show();
    await screen.findByText("Won a prize");
    click(button("edit"));
    click(button("Update entry"));
    expect(await screen.findByText(copy.ENTRY_GONE_ON_SAVE)).toBeTruthy();
    expect(maybeButton("edit")).toBe(null); // the dead row left the list
    click(button("Save entry"));
    await waitFor(() => expect(api.sent("POST", "/profile/entries")).toHaveLength(1));
  });

  it("never lets an admin re-save another account's deleted entry as their own", async () => {
    auth.identity = ADMIN;
    const api = serve([achievement({ owner: "p-other" })], {
      "PUT /profile/entries/e1": reply(404, { detail: "Unknown entry" }),
    });
    show();
    await screen.findByText("Won a prize");
    click(button("edit"));
    click(button("Update entry"));
    expect(await screen.findByText(copy.ENTRY_GONE_OTHERS)).toBeTruthy();
    expect(maybeButton("Save entry")).toBe(null);
    expect(maybeButton("Update entry")).toBe(null);
    expect(maybeButton("Won a prize")).toBe(null);
    expect(api.sent("POST", "/profile/entries")).toHaveLength(0);
  });

  it("lists checkpoint answers without an edit, and says why", async () => {
    serve([{ id: "g1", owner: "p-me", section: "gap_answers", record: { requirement: "Kubernetes" } }]);
    show();
    await screen.findByText("Kubernetes");
    expect(row("Kubernetes").getByText(copy.BUILD_PROFILE_GAP_TAG)).toBeTruthy();
    expect(maybeButton("edit")).toBe(null);
    expect(button(copy.ENTRY_DELETE)).toBeTruthy();
    expect(screen.getByText(copy.BUILD_PROFILE_GAP_NOTE)).toBeTruthy();
  });

  it("shows that an entry is saved but not searchable", async () => {
    serve([achievement({ index_error: "indexing failed" })]);
    show();
    expect((await screen.findByText("saved, not searchable yet")).getAttribute("title")).toBe("indexing failed");
  });

  it("deletes only after a second click", async () => {
    const api = serve([achievement({ id: "a b" })], { "DELETE /profile/entries/a%20b": reply(204) });
    show();
    await screen.findByText("Won a prize");
    click(button(copy.ENTRY_DELETE));
    expect(screen.getByText(copy.ENTRY_DELETE_CONFIRM)).toBeTruthy();
    click(button(copy.ENTRY_DELETE_NO));
    expect(screen.queryByText(copy.ENTRY_DELETE_CONFIRM)).toBe(null);
    expect(api.sent("DELETE", "/profile/entries/a%20b")).toHaveLength(0);
    click(button(copy.ENTRY_DELETE));
    click(button(copy.ENTRY_DELETE_YES));
    await waitFor(() => expect(screen.queryByText("Won a prize")).toBe(null));
    expect(api.sent("DELETE", "/profile/entries/a%20b")).toHaveLength(1);
  });

  it("warns an admin that an entry is someone else's", async () => {
    auth.identity = ADMIN;
    serve([achievement({ owner: "p-other" })]);
    show();
    await screen.findByText("Won a prize");
    click(button(copy.ENTRY_DELETE));
    expect(screen.getByText(copy.ENTRY_DELETE_CONFIRM_OTHERS)).toBeTruthy();
  });

  it("treats a 404 on delete as done", async () => {
    serve([achievement()], { "DELETE /profile/entries/e1": reply(404, { detail: "Unknown entry" }) });
    show();
    await screen.findByText("Won a prize");
    click(button(copy.ENTRY_DELETE));
    click(button(copy.ENTRY_DELETE_YES));
    await waitFor(() => expect(screen.queryByText("Won a prize")).toBe(null));
  });

  it.each([
    [403, "Not your entry", copy.BUILD_PROFILE_NOT_YOURS],
    [503, "Nothing was deleted; try again.", "Nothing was deleted; try again."],
  ])("keeps the row when a delete fails with %i", async (status, detail, sentence) => {
    serve([achievement()], { "DELETE /profile/entries/e1": reply(status, { detail }) });
    show();
    await screen.findByText("Won a prize");
    click(button(copy.ENTRY_DELETE));
    click(button(copy.ENTRY_DELETE_YES));
    expect(await screen.findByText(sentence)).toBeTruthy();
    expect(screen.getByText("Won a prize")).toBeTruthy();
    expect(button(copy.ENTRY_DELETE_YES).disabled).toBe(false);
  });

  it("clears the form when the entry open in it is deleted", async () => {
    serve([achievement()], { "DELETE /profile/entries/e1": reply(204) });
    show();
    await screen.findByText("Won a prize");
    click(button("edit"));
    expect(button("Update entry")).toBeTruthy();
    click(button(copy.ENTRY_DELETE));
    click(button(copy.ENTRY_DELETE_YES));
    await waitFor(() => expect(maybeButton("Update entry")).toBe(null));
    expect(maybeButton("Won a prize")).toBe(null);
    expect(screen.getByText("What is one achievement you are proud of?")).toBeTruthy();
  });

  it("does not offer delete while a save is in flight", async () => {
    const pending = deferred();
    serve([achievement()], { "PUT /profile/entries/e1": () => pending.promise });
    show();
    await screen.findByText("Won a prize");
    click(button("edit"));
    click(button("Update entry"));
    expect(button(copy.ENTRY_DELETE).disabled).toBe(true);
    await settle(() => pending.resolve(achievement()));
    expect(button(copy.ENTRY_DELETE).disabled).toBe(false);
  });

  it("re-reads on each visit, and a late list cannot bring a deleted entry back", async () => {
    const late = deferred();
    let reads = 0;
    const api = mockApi({
      "GET /profile/entries": () => (reads++ ? late.promise : { entries: [achievement()] }),
      "DELETE /profile/entries/e1": reply(204),
    });
    const view = show();
    await screen.findByText("Won a prize");
    view.update({ active: false });
    view.update({ active: true });
    expect(api.sent("GET", "/profile/entries")).toHaveLength(2);
    click(button(copy.ENTRY_DELETE));
    click(button(copy.ENTRY_DELETE_YES));
    await waitFor(() => expect(screen.queryByText("Won a prize")).toBe(null));
    await settle(() =>
      late.resolve({ entries: [achievement(), achievement({ id: "e9", record: { title: "Newer" } })] })
    );
    expect(screen.getByText("Newer")).toBeTruthy();
    expect(screen.queryByText("Won a prize")).toBe(null);
  });

  // The first read answers `first`; `second` answers every later one.
  const twoReads = (first, second, routes = {}) => {
    let reads = 0;
    return mockApi({
      "GET /profile/entries": () => (reads++ ? second() : { entries: first }),
      ...routes,
    });
  };
  const revisit = (view) => {
    view.update({ active: false });
    view.update({ active: true });
  };
  const rename = () => {
    click(button("edit"));
    click(button("Won a prize"));
    answer("Won two prizes");
    click(button("Update entry"));
  };
  const put = { "PUT /profile/entries/e1": (call) => achievement({ record: call.body.record }) };

  it("drops a row the next list lacks, even one saved before that list was asked for", async () => {
    twoReads([achievement()], () => ({ entries: [] }), put);
    const view = show();
    await screen.findByText("Won a prize");
    rename();
    // The save has landed: the old title is left only in the row until then.
    await waitFor(() => expect(screen.queryByText("Won a prize")).toBe(null));
    revisit(view);
    await waitFor(() => expect(screen.queryByText("Won two prizes")).toBe(null));
    expect(maybeButton("edit")).toBe(null);
  });

  it("keeps an entry saved while the list was on its way", async () => {
    const late = deferred();
    twoReads([achievement()], () => late.promise, put);
    const view = show();
    await screen.findByText("Won a prize");
    revisit(view);
    rename();
    // The save has landed: the old title is left only in the row until then.
    await waitFor(() => expect(screen.queryByText("Won a prize")).toBe(null));
    await settle(() =>
      late.resolve({ entries: [achievement(), achievement({ id: "e9", record: { title: "Newer" } })] })
    );
    expect(screen.getByText("Newer")).toBeTruthy();
    expect(screen.getByText("Won two prizes")).toBeTruthy();
    expect(screen.queryByText("Won a prize")).toBe(null);
  });

  it("still knows whose entry is open after its row left the list", async () => {
    auth.identity = ADMIN;
    twoReads([achievement({ owner: "p-other" })], () => ({ entries: [] }), {
      "PUT /profile/entries/e1": reply(404, { detail: "Unknown entry" }),
    });
    const view = show();
    await screen.findByText("Won a prize");
    click(button("edit"));
    revisit(view);
    await waitFor(() => expect(maybeButton("edit")).toBe(null));
    click(button("Update entry"));
    expect(await screen.findByText(copy.ENTRY_GONE_OTHERS)).toBeTruthy();
    expect(maybeButton("Save entry")).toBe(null);
  });

  it("drops a deleted account's entries, including the one open in the form", async () => {
    auth.identity = ADMIN;
    let entries = [
      achievement({ owner: "p-gone", record: { title: "Gone", impact: "x", date: "y" } }),
      achievement({ id: "e2", record: { title: "Kept", impact: "x", date: "y" } }),
    ];
    const api = mockApi({ "GET /profile/entries": () => ({ entries }) });
    const view = show({ deletedAccounts: 0 });
    await screen.findByText("Gone");
    click(row("Gone").getByRole("button", { name: "edit" }));
    expect(button("Update entry")).toBeTruthy();
    entries = [entries[1]];
    view.update({ deletedAccounts: 1, deletedId: "p-gone" });
    await waitFor(() => expect(screen.queryByText("Gone")).toBe(null));
    expect(maybeButton("Update entry")).toBe(null);
    expect(screen.getByText("Kept")).toBeTruthy();
    expect(api.sent("GET", "/profile/entries")).toHaveLength(2);
  });

  it("brings the rows back if the unanswered delete did not happen", async () => {
    auth.identity = ADMIN;
    const api = serve([achievement({ owner: "p-still" })]);
    const view = show({ deletedAccounts: 0 });
    await screen.findByText("Won a prize");
    view.update({ deletedAccounts: 1, deletedId: "p-still" });
    await waitFor(() => expect(api.sent("GET", "/profile/entries")).toHaveLength(2));
    expect(await screen.findByText("Won a prize")).toBeTruthy();
  });

  it("says the saved list could not be loaded, and retries", async () => {
    let up = false;
    mockApi({
      "GET /profile/entries": () => (up ? { entries: [achievement()] } : reply(500, { detail: "no" })),
    });
    show();
    expect(await screen.findByText("could not load the saved entries")).toBeTruthy();
    up = true;
    click(button("try again"));
    expect(await screen.findByText("Won a prize")).toBeTruthy();
    expect(screen.queryByText("could not load the saved entries")).toBe(null);
  });
});

// --- evidence search ---------------------------------------------------------

describe("SearchPanel", () => {
  const input = () => screen.getByPlaceholderText("e.g. machine learning pipeline experience");
  const search = (text) => {
    type(input(), text);
    fireEvent.keyDown(input(), { key: "Enter" });
  };
  const hit = (id, score, text = id) => ({ id, score, text });

  it("searches the chosen collection, and not for a blank query", async () => {
    const api = mockApi({ "POST /search": { hits: [] } });
    render(<SearchPanel />);
    expect(button("search").disabled).toBe(true);
    search("   ");
    expect(api.calls).toHaveLength(0);
    type(screen.getByRole("combobox"), "learning");
    type(input(), "pipelines");
    click(button("search"));
    expect(await screen.findByText("nothing found")).toBeTruthy();
    expect(api.calls[0].body).toEqual({ query: "pipelines", collection: "learning", k: 5 });
  });

  it("shows match scores between 0 and 100", async () => {
    mockApi({ "POST /search": { hits: [hit("a", 0.874), hit("b", -0.4), hit("c", 1.3)] } });
    render(<SearchPanel />);
    search("x");
    const high = await screen.findByText("87 match");
    expect(high.previousSibling.firstChild.style.width).toBe("87%");
    expect(screen.getByText("0 match").previousSibling.firstChild.style.width).toBe("0%");
    expect(screen.getByText("100 match")).toBeTruthy();
  });

  it.each([
    [409, "The index was built with another model: rebuild it."],
    [503, "Nothing was read."],
  ])("drops the old hits when a search is refused with %i", async (status, detail) => {
    let fail = false;
    mockApi({ "POST /search": () => (fail ? reply(status, { detail }) : { hits: [hit("a", 0.5, "old text")] }) });
    render(<SearchPanel />);
    search("first");
    await screen.findByText("old text");
    fail = true;
    search("second");
    expect(await screen.findByText(detail)).toBeTruthy();
    expect(screen.queryByText("old text")).toBe(null);
    expect(button("search").disabled).toBe(false);
  });

  it("drops the reply to an older search", async () => {
    const first = deferred();
    const second = deferred();
    const queue = [first, second];
    mockApi({ "POST /search": () => queue.shift().promise });
    render(<SearchPanel />);
    search("first");
    search("second");
    await settle(() => second.resolve({ hits: [hit("b", 0.5, "second text")] }));
    await settle(() => first.resolve({ hits: [hit("a", 0.5, "first text")] }));
    expect(screen.getByText("second text")).toBeTruthy();
    expect(screen.queryByText("first text")).toBe(null);
  });

  it("clears hits, and ignores a search still out, when an account is deleted", async () => {
    const pending = deferred();
    let n = 0;
    mockApi({ "POST /search": () => (n++ ? pending.promise : { hits: [hit("a", 0.5, "their text")] }) });
    const view = render(<SearchPanel deletedAccounts={0} />);
    search("first");
    await screen.findByText("their text");
    search("again");
    view.rerender(<SearchPanel deletedAccounts={1} />);
    expect(screen.queryByText("their text")).toBe(null);
    expect(button("search").disabled).toBe(false);
    await settle(() => pending.resolve({ hits: [hit("a", 0.5, "their text")] }));
    expect(screen.queryByText("their text")).toBe(null);
  });
});

// --- knowledge base ----------------------------------------------------------

describe("KnowledgeBase", () => {
  const overview = {
    stores: {
      profile: [{ file: "manual_entries", records: 1 }],
      documents: [],
      claim_boundaries: [{ file: "do_not_claim", records: 2 }],
    },
    vectors: { profile: 3, documents: 4 },
  };

  const serve = (routes = {}) =>
    mockApi({
      "GET /kb": overview,
      "GET /kb/profile/manual_entries": { total: 40, records: [{ title: "First", empty: "", none: null, list: [] }] },
      ...routes,
    });

  const show = (props = {}) => {
    const view = render(<KnowledgeBase active {...props} />);
    return { ...view, update: (next) => view.rerender(<KnowledgeBase active {...props} {...next} />) };
  };

  it("counts what is searchable and opens a file, 25 records at most", async () => {
    const api = serve();
    const { container } = show();
    click(await screen.findByRole("button", { name: /manual entries/ }));
    await screen.findByText("First");
    expect(api.sent("GET", "/kb/profile/manual_entries")[0].full).toBe("/kb/profile/manual_entries?limit=25");
    expect(container.textContent).toContain("7 entries searchable");
    expect(screen.getByText("showing 1 of 40")).toBeTruthy();
    // Empty values are left out of a record.
    expect(screen.queryByText("empty")).toBe(null);
    expect(screen.queryByText("none")).toBe(null);
    expect(screen.queryByText("list")).toBe(null);
  });

  it("shows a record as the server sends it, and clears it on changing store", async () => {
    serve({ "GET /kb/claim_boundaries/do_not_claim": { records: [{ claim: "PhD" }, { claim: "10 years" }] } });
    show();
    click(await screen.findByRole("button", { name: "Claim boundaries" }));
    click(button(/do not claim/));
    await screen.findByText("PhD");
    expect(screen.getByText("showing 2 of 2")).toBeTruthy();
    click(button("Documents"));
    expect(screen.queryByText("PhD")).toBe(null);
    expect(screen.getByText("empty")).toBeTruthy();
    expect(screen.getByText("Pick a file on the left to browse its entries.")).toBeTruthy();
  });

  it("re-reads the open file and the overview when opened again", async () => {
    let title = "First";
    const api = serve({ "GET /kb/profile/manual_entries": () => ({ records: [{ title }] }) });
    const view = show();
    click(await screen.findByRole("button", { name: /manual entries/ }));
    await screen.findByText("First");
    title = "Edited";
    view.update({ active: false });
    expect(api.sent("GET", "/kb/profile/manual_entries")).toHaveLength(1);
    view.update({ active: true });
    expect(await screen.findByText("Edited")).toBeTruthy();
    expect(screen.queryByText("First")).toBe(null);
    expect(api.sent("GET", "/kb")).toHaveLength(2);
  });

  it("says a file could not be opened, and retries it", async () => {
    let up = false;
    serve({
      "GET /kb/profile/manual_entries": () => (up ? { records: [{ title: "Back" }] } : reply(503, { detail: "busy" })),
    });
    show();
    click(await screen.findByRole("button", { name: /manual entries/ }));
    expect(await screen.findByText("could not open manual_entries")).toBeTruthy();
    expect(screen.queryByText("loading…")).toBe(null);
    up = true;
    click(button("try again"));
    expect(await screen.findByText("Back")).toBeTruthy();
  });

  it("says the knowledge base could not be loaded instead of loading forever", async () => {
    let up = false;
    mockApi({
      "GET /kb": () => {
        if (!up) throw new TypeError("network");
        return overview;
      },
    });
    show();
    expect(await screen.findByText("could not load the knowledge base")).toBeTruthy();
    expect(screen.getByText("cannot reach the backend")).toBeTruthy();
    up = true;
    click(button("try again"));
    expect(await screen.findByRole("button", { name: /manual entries/ })).toBeTruthy();
  });

  it("hands an account delete on to the search box", async () => {
    serve({ "POST /search": { hits: [{ id: "a", score: 0.5, text: "their text" }] } });
    const view = show({ deletedAccounts: 0 });
    const input = await screen.findByPlaceholderText("e.g. machine learning pipeline experience");
    type(input, "x");
    fireEvent.keyDown(input, { key: "Enter" });
    await screen.findByText("their text");
    view.update({ deletedAccounts: 1 });
    expect(screen.queryByText("their text")).toBe(null);
  });
});

// --- failure screens ---------------------------------------------------------

describe("BackendError", () => {
  it("names the status that came back and retries", () => {
    const onRetry = vi.fn();
    render(<BackendError error={{ status: 404, message: "no auth routes" }} onRetry={onRetry} />);
    expect(screen.getByText("backend unavailable · 404")).toBeTruthy();
    expect(screen.getByText("no auth routes")).toBeTruthy();
    click(button("Retry"));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("shows no number when nothing answered", () => {
    render(<BackendError error={{ status: 0, message: "cannot reach" }} onRetry={() => {}} />);
    expect(screen.getByText("backend unavailable")).toBeTruthy();
  });
});

describe("ErrorBoundary", () => {
  it("keeps a throwing panel to itself and lets it try again", () => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    let broken = true;
    function Panel() {
      if (broken) throw new Error("bad render");
      return <div>panel is back</div>;
    }
    render(
      <>
        <ErrorBoundary name="runs"><Panel /></ErrorBoundary>
        <ErrorBoundary name="kb"><div>neighbour</div></ErrorBoundary>
      </>
    );
    expect(screen.getByText("this panel hit an error · runs")).toBeTruthy();
    expect(screen.getByText("bad render")).toBeTruthy();
    expect(screen.getByText("neighbour")).toBeTruthy();
    expect(log.mock.calls.some((args) => args[0] === "[runs]")).toBe(true);
    broken = false;
    click(button("try again"));
    expect(screen.getByText("panel is back")).toBeTruthy();
  });
});
