// The admin console: requests, tokens, accounts (with delete), audit log, the
// one-time token card, the shared pieces, and how App wires a delete to the
// other views.
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, renderHook, screen, fireEvent, act, waitFor, within } from "@testing-library/react";

import App from "../src/App.jsx";
import AdminPanel from "../src/components/AdminPanel.jsx";
import AdminRequests from "../src/components/AdminRequests.jsx";
import AdminTokens from "../src/components/AdminTokens.jsx";
import AdminAccounts from "../src/components/AdminAccounts.jsx";
import AdminAudit from "../src/components/AdminAudit.jsx";
import SecretReveal from "../src/components/SecretReveal.jsx";
import { when, errorText, unsettled } from "../src/components/adminUi.jsx";
import { useAdminSummary, waitingCount } from "../src/useAdminSummary.js";
import { usePaged } from "../src/usePaged.js";
import { keepLostNames, peekLostNames, clearLostNames, hasShownSecret } from "../src/shownSecret.js";
import { ApiError } from "../src/api.js";
import * as copy from "../src/copy.js";
import { mockApi, reply, deferred } from "./helpers.js";

beforeEach(() => {
  // jsdom has no scrollIntoView; SecretReveal calls it on mount.
  Element.prototype.scrollIntoView = vi.fn();
  clearLostNames(); // module state that outlives a test
});

afterEach(() => {
  delete Element.prototype.scrollIntoView;
  delete document.execCommand;
  delete navigator.clipboard;
});

// --- helpers -----------------------------------------------------------------

const click = (el) => fireEvent.click(el);
const button = (name, scope = screen) => scope.getByRole("button", { name });
const maybeButton = (name, scope = screen) => scope.queryByRole("button", { name });
const type = (el, value) => fireEvent.change(el, { target: { value } });
const rowOf = (text, scope = screen) => within(scope.getByText(text).closest('div[class*="px-3 py-2.5"]'));

const leavingIsBlocked = () => {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
};

const requestRow = (over = {}) => ({
  id: "req1", identifier: "Dana Lee", kind: "signup", status: "pending",
  created: "2026-01-02T10:11:12+00:00", note: null, has_password: false, same_name_pending: 0,
  ...over,
});

const tokenRow = (over = {}) => ({
  id: "tok1", identifier: "Dana Lee", status: "active", prefix: "abc123", profile_id: "p-1",
  runs_remaining: 2, runs_allowed: 5, created: "2026-01-02T10:00:00", last_used_at: null,
  ...over,
});

const accountRow = (over = {}) => ({
  profile_id: "p-1", display: "Dana Lee", created: "2026-01-02T10:00:00", live_token_id: "tok1",
  runs_remaining: 2, runs_allowed: 5, tokens_live: 1, tokens_total: 1, pending_requests: 0,
  has_password: false, ...over,
});

const tokens = (rows, over = {}) => ({ tokens: rows, total: rows.length, next_cursor: null, ...over });
const accounts = (rows, over = {}) => ({ accounts: rows, total: rows.length, next_cursor: null, ...over });
const noRequests = { requests: [] };

const gets = (api, path) => api.sent("GET", path);

// --- shared pieces -----------------------------------------------------------

describe("adminUi helpers", () => {
  it("shows a time to the minute and a dash when there is none", () => {
    expect(when("2026-03-04T05:06:07+00:00")).toBe("2026-03-04 05:06");
    expect(when(null)).toBe("—");
    expect(when(undefined)).toBe("—");
  });

  it("prefers the server's own sentence over the status line", () => {
    expect(errorText(new ApiError(409, "Already revoked."))).toBe("Already revoked.");
    expect(errorText(new Error("boom"))).toBe("boom");
    expect(errorText({})).toBe("something went wrong");
  });

  it("calls a change unsettled only when nothing says whether it happened", () => {
    expect(unsettled(new ApiError(0, "x"))).toBe(true);
    expect(unsettled(new SyntaxError("bad body"))).toBe(true);
    expect(unsettled(new ApiError(500, "x"))).toBe(true);
    expect(unsettled(new ApiError(502, "x"))).toBe(true);
    expect(unsettled(new ApiError(503, "x"))).toBe(false); // the backend's "nothing changed"
    expect(unsettled(new ApiError(409, "x"))).toBe(false);
    expect(unsettled(new ApiError(400, "x"))).toBe(false);
  });
});

// --- paging ------------------------------------------------------------------

describe("usePaged", () => {
  const rowsOf = (n, from = 0) => Array.from({ length: n }, (_, i) => from + i);

  it("loads nothing until it is active", async () => {
    const fetchPage = vi.fn(async () => ({ rows: [] }));
    const hook = renderHook(({ active }) => usePaged(fetchPage, "k", active), { initialProps: { active: false } });
    expect(fetchPage).not.toHaveBeenCalled();
    hook.rerender({ active: true });
    await waitFor(() => expect(hook.result.current.rows).toEqual([]));
    expect(fetchPage).toHaveBeenCalledWith(undefined, 50);
  });

  it("appends the next page, and a reload asks for as many rows as are shown", async () => {
    const fetchPage = vi.fn(async (cursor) =>
      cursor ? { rows: rowsOf(10, 50), next: null } : { rows: rowsOf(50), next: "c1" }
    );
    const hook = renderHook(() => usePaged(fetchPage, "k", true));
    await waitFor(() => expect(hook.result.current.rows).toHaveLength(50));
    await act(async () => hook.result.current.more());
    expect(fetchPage).toHaveBeenLastCalledWith("c1", 50);
    await waitFor(() => expect(hook.result.current.rows).toHaveLength(60));
    await act(async () => hook.result.current.reload());
    expect(fetchPage).toHaveBeenLastCalledWith(undefined, 60);
  });

  it("never asks a reload for more than the server's largest page", async () => {
    const fetchPage = vi.fn(async () => ({ rows: rowsOf(250), next: null }));
    const hook = renderHook(() => usePaged(fetchPage, "k", true));
    await waitFor(() => expect(hook.result.current.rows).toHaveLength(250));
    await act(async () => hook.result.current.reload());
    expect(fetchPage).toHaveBeenLastCalledWith(undefined, 200);
  });

  it("retries the same page that failed, keeping the rows on screen", async () => {
    let fail = true;
    const fetchPage = vi.fn(async (cursor) => {
      if (!cursor) return { rows: [1], next: "c1" };
      if (fail) throw new ApiError(500, "no");
      return { rows: [2], next: null };
    });
    const hook = renderHook(() => usePaged(fetchPage, "k", true));
    await waitFor(() => expect(hook.result.current.rows).toEqual([1]));
    await act(async () => hook.result.current.more());
    expect(hook.result.current.error.status).toBe(500);
    expect(hook.result.current.rows).toEqual([1]);
    fail = false;
    await act(async () => hook.result.current.retry());
    expect(fetchPage).toHaveBeenLastCalledWith("c1", 50);
    expect(hook.result.current.rows).toEqual([1, 2]);
    expect(hook.result.current.error).toBe(null);
  });

  it("drops a reply that arrives after the filters changed", async () => {
    const old = deferred();
    const fresh = deferred();
    const queue = [old, fresh];
    const fetchPage = vi.fn(() => queue.shift().promise);
    const hook = renderHook(({ k }) => usePaged(fetchPage, k, true), { initialProps: { k: "a" } });
    hook.rerender({ k: "b" });
    await act(async () => fresh.resolve({ rows: ["new"] }));
    await act(async () => old.resolve({ rows: ["old"] }));
    expect(hook.result.current.rows).toEqual(["new"]);
  });

  it("ignores a second 'more' while one is loading", async () => {
    const second = deferred();
    const fetchPage = vi.fn((cursor) => (cursor ? second.promise : Promise.resolve({ rows: [1], next: "c1" })));
    const hook = renderHook(() => usePaged(fetchPage, "k", true));
    await waitFor(() => expect(hook.result.current.rows).toEqual([1]));
    act(() => hook.result.current.more());
    act(() => hook.result.current.more());
    expect(fetchPage).toHaveBeenCalledTimes(2);
    await act(async () => second.resolve({ rows: [2] }));
  });
});

// --- counts ------------------------------------------------------------------

describe("useAdminSummary", () => {
  const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

  it("asks nothing for a non-admin, since that call is an audited 403", async () => {
    const api = mockApi({});
    const hook = renderHook(() => useAdminSummary(false));
    await act(async () => hook.result.current.reload());
    expect(api.calls).toHaveLength(0);
    expect(hook.result.current.summary).toBe(null);
  });

  it("polls once a minute and no faster", async () => {
    vi.useFakeTimers();
    const api = mockApi({ "GET /admin/summary": { accounts: 1 } });
    renderHook(() => useAdminSummary(true));
    await tick(0);
    expect(api.calls).toHaveLength(1);
    await tick(59000);
    expect(api.calls).toHaveLength(1);
    await tick(1000);
    expect(api.calls).toHaveLength(2);
  });

  it("keeps the last counts when a later read fails", async () => {
    let n = 0;
    mockApi({ "GET /admin/summary": () => (n++ ? reply(500, { detail: "down" }) : { accounts: 4 }) });
    const hook = renderHook(() => useAdminSummary(true));
    await waitFor(() => expect(hook.result.current.summary).toEqual({ accounts: 4 }));
    await act(async () => hook.result.current.reload());
    await waitFor(() => expect(hook.result.current.error?.status).toBe(500));
    expect(hook.result.current.summary).toEqual({ accounts: 4 });
  });

  it("drops the counts when the admin signs out, including a reply still on its way", async () => {
    const late = deferred();
    mockApi({ "GET /admin/summary": () => late.promise });
    const hook = renderHook(({ on }) => useAdminSummary(on), { initialProps: { on: true } });
    hook.rerender({ on: false });
    await act(async () => {
      late.resolve({ accounts: 9 });
      await new Promise((done) => setTimeout(done, 0)); // let the whole reply chain run
    });
    expect(hook.result.current.summary).toBe(null);
  });

  it("counts sign-ups and top-ups waiting, and 0 while unknown", () => {
    expect(waitingCount(null)).toBe(0);
    expect(waitingCount({ requests: { pending_signup: 2, pending_topup: 3 } })).toBe(5);
  });
});

// --- the one-time token card -------------------------------------------------

describe("SecretReveal", () => {
  const secret = { tokenId: "tok9", token: "raw-secret-value", identifier: "Dana Lee" };

  it("shows the whole token, who it is for, and that it is shown once", () => {
    const { container } = render(<SecretReveal secret={secret} onDismiss={() => {}} />);
    expect(container.querySelector("code").textContent).toBe("raw-secret-value");
    expect(container.textContent).toContain(copy.tokenIssuedFor("Dana Lee"));
    expect(container.textContent).toContain("tok9");
    expect(screen.getByText(copy.SECRET_ONCE)).toBeTruthy();
    expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
  });

  it("copies the raw token and says so for a moment", async () => {
    vi.useFakeTimers();
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    render(<SecretReveal secret={secret} onDismiss={() => {}} />);
    await act(async () => click(button("Copy")));
    expect(writeText).toHaveBeenCalledWith("raw-secret-value");
    expect(button("copied ✓")).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(button("Copy")).toBeTruthy();
  });

  it("says to copy by hand when the browser refuses", async () => {
    document.execCommand = vi.fn(() => false);
    render(<SecretReveal secret={secret} onDismiss={() => {}} />);
    await act(async () => click(button("Copy")));
    expect(screen.getByText(copy.SECRET_COPY_FAILED)).toBeTruthy();
  });

  it("hides only after a second click", () => {
    const onDismiss = vi.fn();
    render(<SecretReveal secret={secret} onDismiss={onDismiss} />);
    click(button("Hide"));
    expect(screen.getByText(copy.SECRET_HIDE_CONFIRM)).toBeTruthy();
    click(button("Cancel"));
    expect(screen.queryByText(copy.SECRET_HIDE_CONFIRM)).toBe(null);
    expect(onDismiss).not.toHaveBeenCalled();
    click(button("Hide"));
    click(button(copy.SECRET_HIDE));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});

// --- requests ----------------------------------------------------------------

describe("AdminRequests", () => {
  const show = (over = {}) => {
    const props = {
      active: true, waiting: null, showWaiting: 0, onSecret: vi.fn(), onChanged: vi.fn(), ...over,
    };
    const view = render(<AdminRequests {...props} />);
    return { ...view, props, update: (next) => view.rerender(<AdminRequests {...props} {...next} />) };
  };

  it("lists pending requests first, with their marks", async () => {
    const api = mockApi({
      "GET /auth/requests": {
        requests: [requestRow({ kind: "topup", has_password: true, note: "please", same_name_pending: 2 })],
      },
    });
    const { container } = show();
    await screen.findByText("Dana Lee");
    expect(api.calls[0].full).toBe("/auth/requests?status=pending");
    expect(screen.getByText(copy.REQUEST_TOPUP_TAG, { selector: "span" })).toBeTruthy();
    expect(screen.getByText(copy.REQUEST_PASSWORD_TAG)).toBeTruthy();
    expect(screen.getByText("please")).toBeTruthy();
    expect(container.textContent).toContain(copy.sameNamePending(2));
    expect(container.textContent).toContain("2026-01-02 10:11");
  });

  it("filters on the server, and 'all' sends no status", async () => {
    const api = mockApi({ "GET /auth/requests": noRequests });
    show();
    await screen.findByText("no requests waiting");
    click(button("all"));
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/auth/requests"));
    type(screen.getByLabelText("kind of request"), "topup");
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/auth/requests?kind=topup"));
    click(button("rejected"));
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/auth/requests?status=rejected&kind=topup"));
  });

  it("offers no action on a decided request", async () => {
    mockApi({
      "GET /auth/requests": {
        requests: [requestRow({ status: "approved", resolved: "2026-02-03T04:05:00" })],
      },
    });
    const { container } = show();
    await screen.findByText("Dana Lee");
    expect(maybeButton("Approve")).toBe(null);
    expect(maybeButton("Reject")).toBe(null);
    expect(container.textContent).toContain("approved 2026-02-03 04:05");
  });

  it("hands a new token up and re-reads the list and counts", async () => {
    const api = mockApi({
      "GET /auth/requests": { requests: [requestRow()] },
      "POST /auth/requests/req1/approve": { id: "tok9", token: "raw-token", profile_id: "p-9" },
    });
    const { props } = show();
    await screen.findByText("Dana Lee");
    const reads = gets(api, "/auth/requests").length;
    props.onChanged.mockClear();
    click(button("Approve"));
    await waitFor(() =>
      expect(props.onSecret).toHaveBeenCalledWith({
        tokenId: "tok9", token: "raw-token", identifier: "Dana Lee", profileId: "p-9",
      })
    );
    await waitFor(() => expect(gets(api, "/auth/requests").length).toBeGreaterThan(reads));
    expect(props.onChanged).toHaveBeenCalled();
  });

  it("says there is no token for a password sign-up", async () => {
    mockApi({
      "GET /auth/requests": { requests: [requestRow()] },
      "POST /auth/requests/req1/approve": { ok: true, password_account: true, id: "tok9" },
    });
    const { props } = show();
    await screen.findByText("Dana Lee");
    click(button("Approve"));
    expect(await screen.findByText(copy.approvedPassword("Dana Lee"))).toBeTruthy();
    expect(props.onSecret).not.toHaveBeenCalled();
  });

  it("reports the new balance for an approved top-up", async () => {
    mockApi({
      "GET /auth/requests": { requests: [requestRow({ kind: "topup" })] },
      "POST /auth/requests/req1/approve": { id: "tok1", runs_remaining: 3 },
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Approve"));
    expect(await screen.findByText(copy.approvedTopup("Dana Lee", 3))).toBeTruthy();
    click(button("close ✕"));
    expect(screen.queryByText(copy.approvedTopup("Dana Lee", 3))).toBe(null);
  });

  it("asks before approving a name others are waiting for", async () => {
    const api = mockApi({
      "GET /auth/requests": { requests: [requestRow({ same_name_pending: 1 })] },
      "POST /auth/requests/req1/approve": { password_account: true },
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Approve"));
    expect(screen.getByText(copy.APPROVE_CONTESTED)).toBeTruthy();
    expect(api.sent("POST", "/auth/requests/req1/approve")).toHaveLength(0);
    click(button("Approve this one"));
    await screen.findByText(copy.approvedPassword("Dana Lee"));
    expect(api.sent("POST", "/auth/requests/req1/approve")).toHaveLength(1);
  });

  it("asks before rejecting, and Cancel sends nothing", async () => {
    const row = requestRow({ has_password: true });
    const api = mockApi({
      "GET /auth/requests": { requests: [row] },
      "POST /auth/requests/req1/reject": { id: "req1", status: "rejected" },
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Reject"));
    expect(screen.getByText(copy.rejectConfirm(row))).toBeTruthy();
    click(button("Cancel"));
    expect(api.sent("POST", "/auth/requests/req1/reject")).toHaveLength(0);
    click(button("Reject"));
    click(button("Reject"));
    expect(await screen.findByText(copy.rejectedRequest("Dana Lee"))).toBeTruthy();
    expect(api.sent("POST", "/auth/requests/req1/reject")).toHaveLength(1);
  });

  it.each([
    ["a 409 shows the server's reason", reply(409, { detail: "That request was already approved." }), "That request was already approved."],
    ["a 503 shows the server's reason", reply(503, { detail: "Nothing was changed." }), "Nothing was changed."],
    ["a 500 says to check first", reply(500, { detail: "crash" }), copy.APPROVE_NO_REPLY],
    ["an unreadable 200 says to check first", reply(200, "<html>"), copy.APPROVE_NO_REPLY],
  ])("after an approval, %s and re-reads the list", async (_, answer, sentence) => {
    const api = mockApi({
      "GET /auth/requests": { requests: [requestRow()] },
      "POST /auth/requests/req1/approve": () => answer,
    });
    const { props } = show();
    await screen.findByText("Dana Lee");
    const reads = gets(api, "/auth/requests").length;
    click(button("Approve"));
    expect(await screen.findByText(sentence)).toBeTruthy();
    await waitFor(() => expect(gets(api, "/auth/requests").length).toBeGreaterThan(reads));
    expect(props.onSecret).not.toHaveBeenCalled();
    expect(api.sent("POST", "/auth/requests/req1/approve")).toHaveLength(1); // never retried
  });

  it("says to check the list when a reject gets no answer", async () => {
    mockApi({
      "GET /auth/requests": { requests: [requestRow()] },
      "POST /auth/requests/req1/reject": () => {
        throw new TypeError("network");
      },
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Reject"));
    click(button("Reject"));
    expect(await screen.findByText(copy.REJECT_NO_REPLY)).toBeTruthy();
  });

  it("says the list differs from the waiting count instead of reloading", async () => {
    const api = mockApi({ "GET /auth/requests": { requests: [requestRow()] } });
    const view = show({ waiting: 3 });
    expect(await screen.findByText(copy.REQUESTS_CHANGED)).toBeTruthy();
    const reads = gets(api, "/auth/requests").length;
    view.update({ waiting: 4 });
    expect(gets(api, "/auth/requests")).toHaveLength(reads);
    view.update({ waiting: 1 });
    expect(screen.queryByText(copy.REQUESTS_CHANGED)).toBe(null);
  });

  it("does not compare the count under a kind filter", async () => {
    const api = mockApi({ "GET /auth/requests": { requests: [requestRow()] } });
    show({ waiting: 3 });
    await screen.findByText(copy.REQUESTS_CHANGED);
    type(screen.getByLabelText("kind of request"), "signup");
    // The row is back, so the filtered list has loaded: an empty, still-loading
    // list shows no warning whatever the filter.
    await screen.findByText("Dana Lee");
    expect(api.calls.at(-1).full).toBe("/auth/requests?status=pending&kind=signup");
    expect(screen.queryByText(copy.REQUESTS_CHANGED)).toBe(null);
  });

  it("returns to every pending request when the console's banner asks", async () => {
    const api = mockApi({ "GET /auth/requests": noRequests });
    const view = show();
    await screen.findByText("no requests waiting");
    click(button("approved"));
    type(screen.getByLabelText("kind of request"), "topup");
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/auth/requests?status=approved&kind=topup"));
    view.update({ showWaiting: 1 });
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/auth/requests?status=pending"));
  });

  it("reloads after an account was deleted", async () => {
    const api = mockApi({ "GET /auth/requests": noRequests });
    const view = show();
    await screen.findByText("no requests waiting");
    const reads = gets(api, "/auth/requests").length;
    view.update({ deletions: 1 });
    await waitFor(() => expect(gets(api, "/auth/requests")).toHaveLength(reads + 1));
  });

  it("offers to try again when the list cannot be read", async () => {
    let up = false;
    mockApi({ "GET /auth/requests": () => (up ? noRequests : reply(500, { detail: "database is away" })) });
    show();
    expect(await screen.findByText("database is away")).toBeTruthy();
    up = true;
    click(button("try again"));
    expect(await screen.findByText("no requests waiting")).toBeTruthy();
  });
});

// --- tokens ------------------------------------------------------------------

describe("AdminTokens", () => {
  const show = (over = {}) => {
    const props = {
      active: true, maxGrant: 10, onSecret: vi.fn(), onChanged: vi.fn(), onAudit: vi.fn(),
      onDead: vi.fn(), onDoubt: vi.fn(), ...over,
    };
    const view = render(<AdminTokens {...props} />);
    return { ...view, props, update: (next) => view.rerender(<AdminTokens {...props} {...next} />) };
  };

  it("lists rows with balance and use, and no Revoke on a revoked one", async () => {
    const api = mockApi({
      "GET /admin/tokens": tokens([
        tokenRow(),
        tokenRow({ id: "tok2", identifier: "Old One", status: "revoked", profile_id: null,
          revoked_at: "2026-01-05T00:00:00", revoked_by: "admin:root" }),
      ]),
    });
    const { container } = show();
    await screen.findByText("Old One");
    expect(api.calls[0].full).toBe("/admin/tokens?limit=50");
    expect(container.textContent).toContain("2 tokens");
    expect(container.textContent).toContain(copy.runsUsedText(5, 2));
    expect(container.textContent).toContain("revoked 2026-01-05 00:00 by admin:root");
    expect(button("Revoke", rowOf("Dana Lee"))).toBeTruthy();
    expect(maybeButton("Revoke", rowOf("Old One"))).toBe(null);
    expect(button("Reissue", rowOf("Old One"))).toBeTruthy();
    expect(maybeButton("Log", rowOf("Old One"))).toBe(null); // no account to read
  });

  it("opens the audit log for a row's account", async () => {
    mockApi({ "GET /admin/tokens": tokens([tokenRow()]) });
    const { props } = show();
    await screen.findByText("Dana Lee");
    click(button("Log"));
    expect(props.onAudit).toHaveBeenCalledWith("p-1");
  });

  it("searches by name or id with the status filter, and clears", async () => {
    const api = mockApi({ "GET /admin/tokens": tokens([]) });
    show();
    await screen.findByText("no tokens match");
    click(button("used up"));
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/admin/tokens?status=used-up&limit=50"));
    const before = api.calls.length;
    type(screen.getByLabelText("search tokens"), "  Dana & co ");
    expect(api.calls).toHaveLength(before); // typing alone asks nothing
    click(button("Search"));
    await waitFor(() =>
      expect(api.calls.at(-1).full).toBe("/admin/tokens?status=used-up&q=Dana%20%26%20co&limit=50")
    );
    click(button("Clear"));
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/admin/tokens?status=used-up&limit=50"));
    expect(screen.getByLabelText("search tokens").value).toBe("");
  });

  it("encodes the cursor when loading more", async () => {
    const api = mockApi({
      "GET /admin/tokens": (call) =>
        call.full.includes("cursor=")
          ? tokens([tokenRow({ id: "tok2", identifier: "Second" })], { total: 2 })
          : tokens([tokenRow()], { total: 2, next_cursor: "2026+00|a" }),
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("load more"));
    await screen.findByText("Second");
    expect(screen.getByText("Dana Lee")).toBeTruthy();
    expect(api.calls.at(-1).full).toBe("/admin/tokens?cursor=2026%2B00%7Ca&limit=50");
  });

  it("issues a token under a trimmed name and hands it up", async () => {
    const api = mockApi({
      "GET /admin/tokens": tokens([]),
      "POST /admin/tokens": { token_id: "tok9", token: "raw", identifier: "New Person", profile_id: "p-9" },
    });
    const { props } = show();
    await screen.findByText("no tokens match");
    expect(button("Issue token").disabled).toBe(true);
    type(screen.getByLabelText("name"), "  New Person ");
    type(screen.getByLabelText("runs"), "4");
    click(button("Issue token"));
    await waitFor(() =>
      expect(props.onSecret).toHaveBeenCalledWith({ tokenId: "tok9", token: "raw", identifier: "New Person", profileId: "p-9" })
    );
    expect(api.sent("POST", "/admin/tokens")[0].body).toEqual({ identifier: "New Person", runs: 4 });
    expect(screen.getByLabelText("name").value).toBe("");
    expect(props.onChanged).toHaveBeenCalled();
  });

  it.each(["0", "11", "1.5", ""])("refuses %j runs without asking the server", async (runs) => {
    const api = mockApi({ "GET /admin/tokens": tokens([]) });
    show();
    await screen.findByText("no tokens match");
    type(screen.getByLabelText("name"), "New Person");
    type(screen.getByLabelText("runs"), runs);
    // Submitted directly: the number input's own min/max would block the click.
    fireEvent.submit(screen.getByLabelText("name").closest("form"));
    expect(screen.getByText(copy.runsProblem(runs, 10))).toBeTruthy();
    expect(api.sent("POST", "/admin/tokens")).toHaveLength(0);
  });

  it.each([
    ["a taken name", reply(409, { detail: "That name is taken." }), "That name is taken."],
    ["a proxy error", reply(504, "<html>"), copy.ISSUE_NO_REPLY],
  ])("does not retry an issue after %s", async (_, answer, sentence) => {
    const api = mockApi({ "GET /admin/tokens": tokens([]), "POST /admin/tokens": () => answer });
    const { props } = show();
    await screen.findByText("no tokens match");
    type(screen.getByLabelText("name"), "New Person");
    click(button("Issue token"));
    expect(await screen.findByText(sentence)).toBeTruthy();
    expect(api.sent("POST", "/admin/tokens")).toHaveLength(1);
    expect(props.onSecret).not.toHaveBeenCalled();
    expect(screen.getByLabelText("name").value).toBe("New Person");
  });

  it("revokes after a confirm, retiring any card that shows the token", async () => {
    const api = mockApi({
      "GET /admin/tokens": tokens([tokenRow({ id: "tok/1" })]),
      "POST /admin/tokens/tok%2F1/revoke": { id: "tok/1", had_password: true },
    });
    const { props, container } = show();
    await screen.findByText("Dana Lee");
    click(button("Revoke"));
    expect(screen.getByText(copy.revokeConfirm("Dana Lee"))).toBeTruthy();
    expect(api.sent("POST", "/admin/tokens/tok%2F1/revoke")).toHaveLength(0);
    const reads = gets(api, "/admin/tokens").length;
    click(button("Revoke"));
    await waitFor(() => expect(props.onDead).toHaveBeenCalledWith("tok/1"));
    await waitFor(() =>
      expect(container.textContent).toContain(`${copy.revokedToken("Dana Lee")} ${copy.PASSWORD_ENDED}`)
    );
    await waitFor(() => expect(gets(api, "/admin/tokens").length).toBeGreaterThan(reads));
    expect(props.onChanged).toHaveBeenCalled();
  });

  it("does not mention a password the account never had", async () => {
    mockApi({
      "GET /admin/tokens": tokens([tokenRow()]),
      "POST /admin/tokens/tok1/revoke": { had_password: false },
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Revoke"));
    click(button("Revoke"));
    expect(await screen.findByText(copy.revokedToken("Dana Lee"))).toBeTruthy();
    expect(screen.queryByText(new RegExp(copy.PASSWORD_ENDED))).toBe(null);
  });

  it.each([
    [true, copy.REISSUE_PASSWORD_GONE],
    [false, null],
  ])("reissues: old card out, new token up (had password: %s)", async (had, note) => {
    mockApi({
      "GET /admin/tokens": tokens([tokenRow()]),
      "POST /admin/tokens/tok1/reissue": {
        token_id: "tok2", token: "raw2", identifier: "Dana Lee", profile_id: "p-1", had_password: had,
      },
    });
    const { props } = show();
    await screen.findByText("Dana Lee");
    click(button("Reissue"));
    expect(screen.getByText(copy.reissueConfirm("Dana Lee"))).toBeTruthy();
    click(button("Reissue"));
    await waitFor(() =>
      expect(props.onSecret).toHaveBeenCalledWith({
        tokenId: "tok2", token: "raw2", identifier: "Dana Lee", profileId: "p-1", note,
      })
    );
    expect(props.onDead).toHaveBeenCalledWith("tok1");
  });

  it("drops the card on a 409: the token was already replaced elsewhere", async () => {
    mockApi({
      "GET /admin/tokens": tokens([tokenRow()]),
      "POST /admin/tokens/tok1/revoke": reply(409, { detail: "That token is already revoked." }),
    });
    const { props } = show();
    await screen.findByText("Dana Lee");
    click(button("Revoke"));
    click(button("Revoke"));
    expect(await screen.findByText("That token is already revoked.")).toBeTruthy();
    expect(props.onDead).toHaveBeenCalledWith("tok1");
    expect(props.onDoubt).not.toHaveBeenCalled();
  });

  it.each([
    ["revoke", "Revoke", copy.REVOKE_NO_REPLY],
    ["reissue", "Reissue", copy.REISSUE_NO_REPLY],
  ])("marks the card in doubt when a %s gets no answer", async (action, label, sentence) => {
    const api = mockApi({
      "GET /admin/tokens": tokens([tokenRow()]),
      [`POST /admin/tokens/tok1/${action}`]: reply(500, { detail: "crash" }),
    });
    const { props } = show();
    await screen.findByText("Dana Lee");
    click(button(label));
    click(button(label));
    expect(await screen.findByText(sentence)).toBeTruthy();
    expect(props.onDoubt).toHaveBeenCalledWith("tok1");
    expect(props.onDead).not.toHaveBeenCalled();
    expect(api.sent("POST", `/admin/tokens/tok1/${action}`)).toHaveLength(1);
  });
});

// --- accounts ----------------------------------------------------------------

describe("AdminAccounts", () => {
  const show = (over = {}) => {
    const props = {
      active: true, maxGrant: 10, onSecret: vi.fn(), onChanged: vi.fn(), onAudit: vi.fn(), onDeleted: vi.fn(), ...over,
    };
    return { ...render(<AdminAccounts {...props} />), props };
  };

  it("shows what each account has, and which action fits it", async () => {
    mockApi({
      "GET /admin/accounts": accounts([
        accountRow({ has_password: true, pending_requests: 2 }),
        accountRow({ profile_id: "p-2", display: "No Token", live_token_id: null, tokens_live: 0, tokens_total: 2 }),
        accountRow({ profile_id: "p-3", display: "Two Live", tokens_live: 2, tokens_total: 2 }),
      ]),
    });
    show();
    await screen.findByText("Two Live");
    const first = rowOf("Dana Lee");
    expect(first.getByText(copy.HAS_PASSWORD_TAG)).toBeTruthy();
    expect(first.getByText(copy.waitingRequests(2))).toBeTruthy();
    expect(button("Add runs", first).disabled).toBe(false);
    expect(maybeButton("Issue token", first)).toBe(null);
    const none = rowOf("No Token");
    expect(button("Issue token", none)).toBeTruthy();
    expect(maybeButton("Add runs", none)).toBe(null);
    const two = rowOf("Two Live");
    expect(button("Add runs", two).disabled).toBe(true);
    expect(two.getByText(copy.SEVERAL_LIVE)).toBeTruthy();
  });

  it("searches on the server", async () => {
    const api = mockApi({ "GET /admin/accounts": accounts([]) });
    show();
    await screen.findByText("no accounts match");
    type(screen.getByLabelText("search accounts"), " p-12 ");
    click(button("Search"));
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/admin/accounts?q=p-12&limit=50"));
    click(button("Clear"));
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/admin/accounts?limit=50"));
  });

  it("adds runs by account id and says a waiting request stays open", async () => {
    const api = mockApi({
      "GET /admin/accounts": accounts([accountRow({ pending_requests: 1 })]),
      "POST /admin/accounts/p-1/grant-runs": { runs_remaining: 7 },
    });
    const { props, container } = show();
    await screen.findByText("Dana Lee");
    click(button("Add runs"));
    type(screen.getByLabelText("runs"), "5");
    expect(screen.getByText(copy.grantConfirm("Dana Lee", "5"))).toBeTruthy();
    click(button("Add runs"));
    await waitFor(() =>
      expect(container.textContent).toContain(`${copy.grantedRuns("Dana Lee", 7)} ${copy.topupStillOpen(1)}`)
    );
    expect(api.sent("POST", "/admin/accounts/p-1/grant-runs")[0].body).toEqual({ runs: 5 });
    expect(screen.queryByLabelText("runs")).toBe(null);
    expect(props.onChanged).toHaveBeenCalled();
  });

  it("accepts exactly the server's limit and refuses one more", async () => {
    const api = mockApi({
      "GET /admin/accounts": accounts([accountRow()]),
      "POST /admin/accounts/p-1/grant-runs": { runs_remaining: 12 },
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Add runs"));
    type(screen.getByLabelText("runs"), "11");
    click(button("Add runs"));
    expect(screen.getByText(copy.runsProblem("11", 10))).toBeTruthy();
    expect(api.sent("POST", "/admin/accounts/p-1/grant-runs")).toHaveLength(0);
    type(screen.getByLabelText("runs"), "10");
    click(button("Add runs"));
    await waitFor(() => expect(api.sent("POST", "/admin/accounts/p-1/grant-runs")).toHaveLength(1));
  });

  it("does not retry a grant that got no answer", async () => {
    const api = mockApi({
      "GET /admin/accounts": accounts([accountRow()]),
      "POST /admin/accounts/p-1/grant-runs": reply(500, { detail: "crash" }),
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Add runs"));
    click(button("Add runs"));
    expect(await screen.findByText(copy.GRANT_NO_REPLY)).toBeTruthy();
    expect(api.sent("POST", "/admin/accounts/p-1/grant-runs")).toHaveLength(1);
    expect(screen.queryByLabelText("runs")).toBe(null); // the form closed
  });

  it("issues a token to an account by id, never by name", async () => {
    const api = mockApi({
      "GET /admin/accounts": accounts([
        accountRow({ live_token_id: null, tokens_live: 0, has_password: true, pending_requests: 1 }),
      ]),
      "POST /admin/tokens": { token_id: "tok9", token: "raw", identifier: "Dana Lee" },
    });
    const { props } = show();
    await screen.findByText("Dana Lee");
    click(button("Issue token"));
    expect(screen.getByText(copy.issueForConfirm("Dana Lee", true, 1))).toBeTruthy();
    click(button("Issue token"));
    await waitFor(() =>
      expect(props.onSecret).toHaveBeenCalledWith({ tokenId: "tok9", token: "raw", identifier: "Dana Lee", profileId: "p-1" })
    );
    expect(api.sent("POST", "/admin/tokens")[0].body).toEqual({ profile_id: "p-1", runs: 2 });
  });

  it("says what to check when issuing to an account gets no answer", async () => {
    mockApi({
      "GET /admin/accounts": accounts([accountRow({ live_token_id: null, tokens_live: 0 })]),
      "POST /admin/tokens": () => {
        throw new TypeError("network");
      },
    });
    show();
    await screen.findByText("Dana Lee");
    click(button("Issue token"));
    click(button("Issue token"));
    expect(await screen.findByText(copy.ACCOUNT_ISSUE_NO_REPLY)).toBeTruthy();
  });

  describe("delete", () => {
    const open = async (answer, row = accountRow()) => {
      const api = mockApi({
        "GET /admin/accounts": accounts([row]),
        "POST /admin/accounts/p-1/delete": answer,
      });
      const view = show();
      await screen.findByText("Dana Lee");
      click(button("Delete"));
      return { api, ...view };
    };
    const confirmWith = (name) => {
      type(screen.getByLabelText("account name"), name);
      click(button("Delete for good"));
    };

    it("is not offered for the server's own admin account", async () => {
      mockApi({ "GET /admin/accounts": accounts([accountRow({ profile_id: "p-__admin__", display: "admin" })]) });
      show();
      await screen.findByText("admin");
      expect(maybeButton("Delete")).toBe(null);
    });

    it("needs a typed name and sends it for the server to check", async () => {
      const { api, props } = await open(reply(200, { ok: true }));
      expect(screen.getByText(copy.adminDeleteConfirm("Dana Lee"))).toBeTruthy();
      expect(button("Delete for good").disabled).toBe(true);
      type(screen.getByLabelText("account name"), "   ");
      expect(button("Delete for good").disabled).toBe(true);
      confirmWith("Dana Lee");
      expect(await screen.findByText(copy.adminDeleted("Dana Lee"))).toBeTruthy();
      expect(api.sent("POST", "/admin/accounts/p-1/delete")[0].body).toEqual({ confirm: "Dana Lee" });
      expect(props.onDeleted).toHaveBeenCalledWith({ id: "p-1", display: "Dana Lee" });
      expect(screen.queryByLabelText("account name")).toBe(null);
      expect(props.onChanged).toHaveBeenCalled();
    });

    it("Cancel sends nothing, and the box starts empty next time", async () => {
      const { api } = await open(reply(200, { ok: true }));
      type(screen.getByLabelText("account name"), "Dana");
      click(button("Cancel"));
      click(button("Delete"));
      expect(screen.getByLabelText("account name").value).toBe("");
      expect(api.sent("POST", "/admin/accounts/p-1/delete")).toHaveLength(0);
    });

    it.each([
      [400, "That is not this account's name."],
      [409, "Refused."],
      [503, "Nothing was deleted; try again."],
    ])("keeps the form open when the server refuses with %i", async (status, detail) => {
      const { props } = await open(reply(status, { detail }));
      confirmWith("Dana");
      expect(await screen.findByText(detail)).toBeTruthy();
      expect(screen.getByLabelText("account name").value).toBe("Dana");
      expect(props.onDeleted).not.toHaveBeenCalled();
    });

    it("treats a 404 as already deleted", async () => {
      const { props } = await open(reply(404, { detail: "No such account" }));
      confirmWith("Dana Lee");
      expect(await screen.findByText(copy.ADMIN_DELETE_GONE)).toBeTruthy();
      expect(props.onDeleted).toHaveBeenCalledWith({ id: "p-1", display: "Dana Lee" });
      expect(screen.queryByLabelText("account name")).toBe(null);
    });

    it("says it is unsure when there is no answer, and re-reads the list", async () => {
      const { api, props } = await open(reply(500, { detail: "crash" }));
      const reads = gets(api, "/admin/accounts").length;
      confirmWith("Dana Lee");
      expect(await screen.findByText(copy.ADMIN_DELETE_NO_REPLY)).toBeTruthy();
      expect(props.onDeleted).toHaveBeenCalledWith({ id: "p-1", display: "Dana Lee", unsure: true });
      await waitFor(() => expect(gets(api, "/admin/accounts").length).toBeGreaterThan(reads));
      expect(api.sent("POST", "/admin/accounts/p-1/delete")).toHaveLength(1);
    });
  });
});

// --- audit log ---------------------------------------------------------------

describe("AdminAudit", () => {
  const entry = {
    ts: "2026-04-05T06:07:08.123+00:00", event: "token_issued", actor: "admin:root",
    profile_id: "p-1", run_id: "abc", fields: { n: 2, more: { b: 1 } },
  };

  it("reads the audit log alone, and renders fields as text", async () => {
    const api = mockApi({ "GET /admin/logs": { entries: [entry], next_cursor: null } });
    const { container } = render(<AdminAudit active target={null} />);
    await screen.findByText("token_issued", { selector: "span" });
    expect(api.calls[0].full).toBe("/admin/logs?kind=audit&limit=50");
    expect(container.textContent).toContain("2026-04-05 06:07:08");
    expect(container.textContent).toContain('n=2  more={"b":1}');
    expect(container.textContent).toContain("run abc");
    expect(screen.getByText(copy.AUDIT_HELP)).toBeTruthy();
  });

  it("applies who, event and account filters", async () => {
    const api = mockApi({ "GET /admin/logs": { entries: [] } });
    render(<AdminAudit active target={null} />);
    await screen.findByText("no entries match");
    type(screen.getByLabelText("who"), "cli");
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/admin/logs?kind=audit&actor=cli&limit=50"));
    type(screen.getByLabelText("event"), " token_issued ");
    type(screen.getByLabelText("account id"), " p-1 ");
    click(button("Apply"));
    await waitFor(() =>
      expect(api.calls.at(-1).full).toBe("/admin/logs?kind=audit&actor=cli&event=token_issued&profile_id=p-1&limit=50")
    );
  });

  it("switches to failed runs: run log, run_error only, no actor", async () => {
    const api = mockApi({ "GET /admin/logs": { entries: [] } });
    render(<AdminAudit active target={null} />);
    await screen.findByText("no entries match");
    type(screen.getByLabelText("who"), "admin");
    type(screen.getByLabelText("log"), "run");
    await waitFor(() => expect(api.calls.at(-1).full).toBe("/admin/logs?kind=run&event=run_error&limit=50"));
    expect(screen.queryByLabelText("who")).toBe(null);
    expect(screen.queryByLabelText("event")).toBe(null);
    expect(screen.getByText(copy.AUDIT_RUNS_HELP)).toBeTruthy();
  });

  it("asks only with the target's filters when opened from a Log button", async () => {
    const api = mockApi({ "GET /admin/logs": { entries: [] } });
    const view = render(<AdminAudit active={false} target={null} />);
    view.rerender(<AdminAudit active target={{ profileId: "p-7", n: 1 }} />);
    await screen.findByText("no entries match");
    expect(api.calls.map((c) => c.full)).toEqual(["/admin/logs?kind=audit&profile_id=p-7&limit=50"]);
    expect(screen.getByLabelText("account id").value).toBe("p-7");
  });

  it("applies the target again on a second click for the same account", async () => {
    const api = mockApi({ "GET /admin/logs": { entries: [] } });
    const view = render(<AdminAudit active target={{ profileId: "p-7", n: 1 }} />);
    await screen.findByText("no entries match");
    type(screen.getByLabelText("account id"), "p-other");
    click(button("Apply"));
    await waitFor(() => expect(api.calls.at(-1).full).toContain("profile_id=p-other"));
    view.rerender(<AdminAudit active target={{ profileId: "p-7", n: 2 }} />);
    await waitFor(() => expect(api.calls.at(-1).full).toContain("profile_id=p-7"));
    expect(screen.getByLabelText("account id").value).toBe("p-7");
  });

  it.each([
    "review_answered",
    "account_delete_started",
    "account_deleted",
  ])("suggests %s as an event name", (name) => {
    mockApi({ "GET /admin/logs": { entries: [] } });
    render(<AdminAudit active={false} target={null} />);
    expect(document.querySelector(`#audit-events option[value="${name}"]`)).toBeTruthy();
  });

  it("re-reads on Refresh", async () => {
    const api = mockApi({ "GET /admin/logs": { entries: [] } });
    render(<AdminAudit active target={null} />);
    await screen.findByText("no entries match");
    click(button("Refresh"));
    await waitFor(() => expect(api.calls).toHaveLength(2));
  });
});

// --- the console as a whole --------------------------------------------------

describe("AdminPanel", () => {
  const summary = {
    requests: { pending_signup: 1, pending_topup: 1 },
    tokens: { active: 3, used_up: 4, revoked: 5, expired: 6 },
    accounts: 7,
    limits: { max_grant_runs: 8 },
  };

  const serve = (routes = {}) =>
    mockApi({
      "GET /auth/requests": noRequests,
      "GET /admin/tokens": tokens([]),
      "GET /admin/accounts": accounts([]),
      "GET /admin/logs": { entries: [] },
      ...routes,
    });

  const show = (over = {}) => {
    const props = {
      active: true, summary, summaryError: null, onChanged: vi.fn(), onAccountDeleted: vi.fn(), ...over,
    };
    const view = render(<AdminPanel {...props} />);
    // The four panes stay mounted; they are the console's last four children.
    const [requests, tokenPane, accountPane, audit] = [...view.container.firstChild.children]
      .slice(-4)
      .map((el) => within(el));
    return { ...view, props, requests, tokenPane, accountPane, audit };
  };

  const issue = async (pane, name = "New Person") => {
    click(button("Tokens"));
    type(pane.getByLabelText("name"), name);
    click(pane.getByRole("button", { name: "Issue token" }));
    await screen.findByText("raw-token");
  };
  const issued = { token_id: "tok9", token: "raw-token", identifier: "New Person", profile_id: "p-9" };

  it("shows the counts and asks for fresh ones when opened", () => {
    serve();
    const { container, props } = show();
    for (const text of ["1sign-ups waiting", "7accounts", "3active tokens", "4used-up tokens", "5revoked tokens", "6expired tokens"])
      expect(container.textContent).toContain(text);
    expect(props.onChanged).toHaveBeenCalled();
  });

  it("shows dashes before the counts arrive, and offers to retry when they fail", () => {
    serve();
    const { container, props } = show({ summary: null, summaryError: new ApiError(500, "counts broke") });
    expect(container.textContent).toContain("—accounts");
    expect(container.textContent).toContain(`${copy.COUNTS_UNAVAILABLE} counts broke`);
    props.onChanged.mockClear();
    click(button("try again"));
    expect(props.onChanged).toHaveBeenCalledTimes(1);
  });

  it("loads only the tab on screen", async () => {
    const api = serve();
    show();
    await waitFor(() => expect(gets(api, "/auth/requests").length).toBeGreaterThan(0));
    expect(gets(api, "/admin/tokens")).toHaveLength(0);
    expect(gets(api, "/admin/accounts")).toHaveLength(0);
    expect(gets(api, "/admin/logs")).toHaveLength(0);
    click(button("Accounts"));
    await waitFor(() => expect(gets(api, "/admin/accounts")).toHaveLength(1));
  });

  it("points back to waiting requests from another tab", () => {
    serve();
    show();
    expect(screen.queryByText(copy.waitingBanner(2))).toBe(null);
    click(button("Tokens"));
    expect(screen.getByText(copy.waitingBanner(2))).toBeTruthy();
    click(button("Show requests"));
    expect(screen.queryByText(copy.waitingBanner(2))).toBe(null);
  });

  it.each([
    [summary, 8],
    [null, copy.MAX_GRANT],
  ])("sizes the runs box from the server's limit (%#)", (value, max) => {
    serve();
    const { tokenPane } = show({ summary: value });
    expect(tokenPane.getByLabelText("runs").getAttribute("max")).toBe(String(max));
  });

  it("keeps a new token on screen across tabs and blocks leaving until it is hidden", async () => {
    serve({ "POST /admin/tokens": issued });
    const { tokenPane } = show();
    expect(leavingIsBlocked()).toBe(false);
    await issue(tokenPane);
    click(button("Audit log"));
    expect(screen.getByText("raw-token")).toBeTruthy();
    expect(hasShownSecret()).toBe(true);
    expect(leavingIsBlocked()).toBe(true);
    click(button("Hide"));
    click(button(copy.SECRET_HIDE));
    expect(screen.queryByText("raw-token")).toBe(null);
    expect(leavingIsBlocked()).toBe(false);
  });

  it("after a forced sign-out says whose token was lost, never its value", async () => {
    serve({ "POST /admin/tokens": issued });
    const first = show();
    await issue(first.tokenPane);
    act(() => keepLostNames()); // what AuthContext does before the console unmounts
    first.unmount();
    const { container } = show();
    expect(screen.getByText(copy.lostTokens(["New Person"]))).toBeTruthy();
    expect(container.textContent).not.toContain("raw-token");
    click(button("close ✕"));
    expect(screen.queryByText(copy.lostTokens(["New Person"]))).toBe(null);
    expect(peekLostNames()).toEqual([]);
  });

  it("takes a revoked token's card down", async () => {
    serve({
      "POST /admin/tokens": issued,
      "GET /admin/tokens": tokens([tokenRow({ id: "tok9", identifier: "New Person" })]),
      "POST /admin/tokens/tok9/revoke": { had_password: false },
    });
    const { tokenPane } = show();
    await issue(tokenPane);
    click(await tokenPane.findByRole("button", { name: "Revoke" }));
    click(tokenPane.getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(screen.queryByText("raw-token")).toBe(null));
  });

  it("marks a card in doubt when a change to its token got no answer", async () => {
    serve({
      "POST /admin/tokens": issued,
      "GET /admin/tokens": tokens([tokenRow({ id: "tok9", identifier: "New Person" })]),
      "POST /admin/tokens/tok9/revoke": reply(500, { detail: "crash" }),
    });
    const { tokenPane } = show();
    await issue(tokenPane);
    click(await tokenPane.findByRole("button", { name: "Revoke" }));
    click(tokenPane.getByRole("button", { name: "Revoke" }));
    expect(await screen.findByText(copy.SECRET_IN_DOUBT)).toBeTruthy();
    expect(screen.getByText("raw-token")).toBeTruthy();
  });

  // Delete an account while a token is on screen.
  const removeAccount = async (accountPane, name) => {
    click(button("Accounts"));
    click(await accountPane.findByRole("button", { name: "Delete" }));
    type(accountPane.getByLabelText("account name"), name);
    click(accountPane.getByRole("button", { name: "Delete for good" }));
  };

  it.each([
    ["same account id", "p-9", "Renamed Since", reply(200, { ok: true }), copy.adminDeleted("Renamed Since"), false, false],
    ["another account with the same name", "p-other", "New Person", reply(200, { ok: true }), copy.adminDeleted("New Person"), true, false],
    ["no answer to the delete", "p-9", "New Person", reply(500, { detail: "x" }), copy.ADMIN_DELETE_NO_REPLY, true, true],
  ])("a deleted account's token card: %s", async (_, id, display, answer, said, stays, doubted) => {
    serve({
      "POST /admin/tokens": issued,
      "GET /admin/accounts": accounts([accountRow({ profile_id: id, display })]),
      [`POST /admin/accounts/${id}/delete`]: answer,
    });
    const { tokenPane, accountPane, props } = show();
    await issue(tokenPane);
    await removeAccount(accountPane, display);
    await accountPane.findByText(said);
    expect(props.onAccountDeleted).toHaveBeenCalledWith(id);
    expect(screen.queryByText("raw-token") !== null).toBe(stays);
    expect(screen.queryByText(copy.SECRET_IN_DOUBT) !== null).toBe(doubted);
  });

  it("matches a card with no account id by name, ignoring extra spaces", async () => {
    serve({
      "GET /auth/requests": { requests: [requestRow({ identifier: "  Dana    Lee " })] },
      "POST /auth/requests/req1/approve": { id: "tok9", token: "raw-token" },
      "GET /admin/accounts": accounts([accountRow()]),
      "POST /admin/accounts/p-1/delete": reply(200, { ok: true }),
    });
    const { requests, accountPane } = show();
    click(await requests.findByRole("button", { name: "Approve" }));
    await screen.findByText("raw-token");
    await removeAccount(accountPane, "Dana Lee");
    await waitFor(() => expect(screen.queryByText("raw-token")).toBe(null));
  });

  it.each(["approve", "reissue"])("matches a card from %s by account id, not by name", async (how) => {
    serve({
      "GET /auth/requests": { requests: [requestRow()] },
      "POST /auth/requests/req1/approve": { id: "tok9", token: "raw-token", profile_id: "p-1" },
      "GET /admin/tokens": tokens([tokenRow()]),
      "POST /admin/tokens/tok1/reissue": { token_id: "tok9", token: "raw-token", identifier: "Dana Lee", profile_id: "p-1" },
      "GET /admin/accounts": accounts([accountRow({ display: "Renamed Since" })]),
      "POST /admin/accounts/p-1/delete": reply(200, { ok: true }),
    });
    const { requests, tokenPane, accountPane } = show();
    if (how === "approve") {
      click(await requests.findByRole("button", { name: "Approve" }));
    } else {
      click(button("Tokens"));
      click(await tokenPane.findByRole("button", { name: "Reissue" }));
      click(tokenPane.getByRole("button", { name: "Reissue" }));
    }
    await screen.findByText("raw-token");
    await removeAccount(accountPane, "Renamed Since");
    await waitFor(() => expect(screen.queryByText("raw-token")).toBe(null));
  });

  it("re-reads tokens and requests when their tab has lost an account's rows", async () => {
    const api = serve({
      "GET /admin/accounts": accounts([accountRow()]),
      "POST /admin/accounts/p-1/delete": reply(200, { ok: true }),
    });
    const { accountPane } = show();
    click(button("Tokens"));
    await waitFor(() => expect(gets(api, "/admin/tokens")).toHaveLength(1));
    const requestReads = gets(api, "/auth/requests").length;
    await removeAccount(accountPane, "Dana Lee");
    await waitFor(() => expect(gets(api, "/admin/tokens")).toHaveLength(2));
    expect(gets(api, "/auth/requests").length).toBeGreaterThan(requestReads);
  });

  it("opens the audit log for an account with one request, already filtered", async () => {
    const api = serve({ "GET /admin/accounts": accounts([accountRow()]) });
    const { accountPane, audit } = show();
    click(button("Accounts"));
    click(await accountPane.findByRole("button", { name: "Log" }));
    await waitFor(() => expect(gets(api, "/admin/logs")).toHaveLength(1));
    expect(gets(api, "/admin/logs")[0].full).toBe("/admin/logs?kind=audit&profile_id=p-1&limit=50");
    expect(audit.getByLabelText("account id").value).toBe("p-1");
  });
});

// --- wiring through the whole app --------------------------------------------

describe("an admin's delete, across the app", () => {
  it("badges the sidebar, and drops the deleted account's entries from Build Profile", async () => {
    localStorage.setItem("agentic.token", "admin-session");
    localStorage.setItem("agentic.session_kind", "admin");
    const entries = [
      { id: "e1", owner: "p-1", section: "projects", record: { title: "Their project" } },
      { id: "e2", owner: "p-2", section: "projects", record: { title: "Other project" } },
    ];
    mockApi({
      "GET /auth/me": { id: "admin", identifier: "root", role: "admin", runs_remaining: null, profile_id: "p-__admin__" },
      "GET /health": { ok: true },
      "GET /admin/summary": { requests: { pending_signup: 2, pending_topup: 0 }, tokens: {}, accounts: 2 },
      "GET /auth/requests": noRequests,
      "GET /profile/entries": { entries },
      "GET /admin/accounts": accounts([accountRow()]),
      "POST /admin/accounts/p-1/delete": reply(200, { ok: true }),
    });
    render(<App />);
    const nav = within(await screen.findByRole("navigation"));
    await waitFor(() => expect(nav.getByTitle("2 waiting").textContent).toBe("2"));

    click(nav.getByRole("button", { name: "Build Profile" }));
    await screen.findByText("Their project");

    click(nav.getByRole("button", { name: /^Admin/ }));
    click(button("Accounts"));
    click(await screen.findByRole("button", { name: "Delete" }));
    type(screen.getByLabelText("account name"), "Dana Lee");
    click(button("Delete for good"));

    await screen.findByText(copy.adminDeleted("Dana Lee"));
    await waitFor(() => expect(screen.queryByText("Their project")).toBe(null));
    expect(screen.getByText("Other project")).toBeTruthy();
  });
});
