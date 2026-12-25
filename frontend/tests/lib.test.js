// The non-screen modules: api.js, the small stores, the hooks and copy.js.
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import {
  ApiError, setToken, setUnauthorizedHandler, get, post, put, del, upload, download,
  queryString, openEvents,
} from "../src/api.js";
import { canRunLive, countsRuns, stopCostsARun } from "../src/roles.js";
import { POLICY, length } from "../src/policy.js";
import { onSignOut, runSignOutHooks } from "../src/signOut.js";
import {
  useShownSecret, hasShownSecret, shownBatch, keepLostNames, peekLostNames, clearLostNames,
} from "../src/shownSecret.js";
import { useUnsavedEdit, hasUnsavedEdit, unsavedEditTexts } from "../src/unsavedEdit.js";
import { copyText } from "../src/clipboard.js";
import { useFetch } from "../src/useFetch.js";
import { usePaged } from "../src/usePaged.js";
import { useAdminSummary, waitingCount } from "../src/useAdminSummary.js";
import * as copy from "../src/copy.js";
import { mockApi, reply, deferred, installEventSource } from "./helpers.js";

const failure = (promise) =>
  promise.then(
    () => {
      throw new Error("expected a rejection");
    },
    (err) => err
  );
const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const headersOf = (n = 0) => globalThis.fetch.mock.calls[n][1].headers;
const unloadIsBlocked = () => {
  const e = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(e);
  return e.defaultPrevented;
};

describe("queryString", () => {
  it("leaves out empty values but keeps zero and false", () => {
    expect(queryString({ a: "x", b: "", c: null, d: undefined, e: 0, f: false })).toBe("?a=x&e=0&f=false");
  });

  it("is empty when nothing is set", () => {
    expect(queryString({ a: "", b: null })).toBe("");
  });

  it("encodes a log cursor", () => {
    expect(queryString({ cursor: "2026+00:00|7" })).toBe("?cursor=2026%2B00%3A00%7C7");
  });
});

describe("api requests", () => {
  it("sends the bearer and a JSON body, and an empty object for a bare POST or PUT", async () => {
    const api = mockApi({ "POST /a": {}, "PUT /a": {} });
    setToken("tok");
    await post("/a");
    await put("/a");
    expect(api.calls.map((c) => c.body)).toEqual([{}, {}]);
    expect(api.calls.map((c) => c.auth)).toEqual(["Bearer tok", "Bearer tok"]);
    expect(headersOf()["content-type"]).toBe("application/json");
  });

  it("sends no credential and no content type on a signed-out GET", async () => {
    mockApi({ "GET /a": {} });
    await get("/a");
    expect(headersOf()).toEqual({});
  });

  it("returns null for 204", async () => {
    mockApi({ "DELETE /a": () => reply(204) });
    expect(await del("/a")).toBe(null);
  });

  it("can send another credential than the page's", async () => {
    const api = mockApi({ "GET /a": {} });
    setToken("new");
    await get("/a", "old");
    expect(api.calls[0].auth).toBe("Bearer old");
  });
});

describe("api errors", () => {
  const errorFor = async (status, body) => {
    mockApi({ "GET /a": () => reply(status, body) });
    return failure(get("/a"));
  };

  it("takes the server's detail sentence", async () => {
    const err = await errorFor(400, { detail: "already awaiting review" });
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(400);
    expect(err.detail).toBe("already awaiting review");
    expect(err.message).toBe("400 already awaiting review");
  });

  it("names the field of a validation failure", async () => {
    const err = await errorFor(422, { detail: [{ loc: ["body", "job_description"], msg: "String too long" }] });
    expect(err.detail).toBe("job_description: String too long");
  });

  it("copes with a validation item that has no loc or msg", async () => {
    expect((await errorFor(422, { detail: [{}] })).detail).toBe("is not valid");
  });

  it("does not put a proxy's HTML page on screen", async () => {
    const err = await errorFor(504, "<html><body>Gateway Time-out</body></html>");
    expect(err.detail).not.toContain("<html>");
    expect(err.status).toBe(504);
  });

  it("keeps a plain text body", async () => {
    expect((await errorFor(500, "Internal Server Error")).detail).toBe("Internal Server Error");
  });

  it("reads a 502 from the proxy as an unreachable server", async () => {
    const err = await errorFor(502, "<html>Bad Gateway</html>");
    expect(err.status).toBe(0);
    expect(err.message).toBe("cannot reach the backend");
  });

  it("keeps a 502 the backend itself answered", async () => {
    const err = await errorFor(502, { detail: "provider failed" });
    expect(err.status).toBe(502);
    expect(err.detail).toBe("provider failed");
  });

  it("turns a network failure into status 0", async () => {
    mockApi({ "GET /a": () => { throw new TypeError("failed to fetch"); } });
    const err = await failure(get("/a"));
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(0);
  });

  it("carries retry_after on a 429, and only a number", async () => {
    expect((await errorFor(429, { detail: "slow down", retry_after: 30 })).retryAfter).toBe(30);
    expect((await errorFor(429, { detail: "slow down", retry_after: "30" })).retryAfter).toBeUndefined();
  });
});

describe("the central 401", () => {
  const refused = () => reply(401, { detail: "no" });

  it("fires for the current credential", async () => {
    mockApi({ "GET /runs": refused });
    const handler = vi.fn();
    setToken("tok");
    setUnauthorizedHandler(handler);
    await failure(get("/runs?mine=1"));
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it.each(["/auth/login", "/auth/me", "/user/login", "/admin/login", "/auth/me?x=1"])(
    "does not fire for %s",
    async (path) => {
      mockApi({ [`GET ${path}`]: refused });
      const handler = vi.fn();
      setToken("tok");
      setUnauthorizedHandler(handler);
      await failure(get(path));
      expect(handler).not.toHaveBeenCalled();
    }
  );

  it("does not fire for a request sent with no credential", async () => {
    mockApi({ "GET /runs": refused });
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    await failure(get("/runs"));
    expect(handler).not.toHaveBeenCalled();
  });

  it("ignores a reply for a credential the page no longer holds", async () => {
    const late = deferred();
    mockApi({ "GET /runs": () => late.promise });
    const handler = vi.fn();
    setToken("old");
    setUnauthorizedHandler(handler);
    const pending = failure(get("/runs"));
    setToken("new");
    late.resolve(refused());
    await pending;
    expect(handler).not.toHaveBeenCalled();
  });

  it("does not fire for a request sent with another credential", async () => {
    mockApi({ "GET /runs": refused });
    const handler = vi.fn();
    setToken("current");
    setUnauthorizedHandler(handler);
    await failure(get("/runs", "ended"));
    expect(handler).not.toHaveBeenCalled();
  });
});

describe("upload", () => {
  function installXhr() {
    const sent = [];
    class FakeXhr {
      constructor() {
        this.headers = {};
        this.upload = {};
        sent.push(this);
      }
      open(method, url) {
        this.method = method;
        this.url = url;
      }
      setRequestHeader(name, value) {
        this.headers[name] = value;
      }
      send(form) {
        this.form = form;
      }
      answer(status, body) {
        this.status = status;
        this.responseText = typeof body === "string" ? body : JSON.stringify(body);
        this.onload();
      }
    }
    vi.stubGlobal("XMLHttpRequest", FakeXhr);
    return sent;
  }
  const file = () => new File(["%PDF-1.4"], "cv.pdf", { type: "application/pdf" });

  it("posts the file as multipart with the bearer and reports progress", async () => {
    const sent = installXhr();
    setToken("tok");
    const progress = vi.fn();
    const done = upload("/profile/cv", file(), progress);
    const xhr = sent[0];
    expect([xhr.method, xhr.url]).toEqual(["POST", "/api/profile/cv"]);
    expect(xhr.headers).toEqual({ authorization: "Bearer tok" });
    expect(xhr.form.get("file").name).toBe("cv.pdf");
    xhr.upload.onprogress({ lengthComputable: true, loaded: 1, total: 4 });
    xhr.upload.onprogress({ lengthComputable: false, loaded: 2, total: 0 });
    expect(progress.mock.calls).toEqual([[0.25]]);
    xhr.answer(200, { cv: { id: "a" } });
    expect(await done).toEqual({ cv: { id: "a" } });
  });

  it("rejects a success whose body is not JSON", async () => {
    const sent = installXhr();
    const done = failure(upload("/profile/cv", file()));
    sent[0].answer(200, "<html>");
    expect((await done).status).toBe(200);
  });

  it("is status 0 when the connection fails", async () => {
    const sent = installXhr();
    const done = failure(upload("/profile/cv", file()));
    sent[0].onerror();
    expect((await done).status).toBe(0);
  });

  it("maps a proxy's 502 and 413 like any request", async () => {
    const sent = installXhr();
    const down = failure(upload("/profile/cv", file()));
    sent[0].answer(502, "<html>");
    expect((await down).status).toBe(0);
    const big = failure(upload("/profile/cv", file()));
    sent[1].answer(413, "<html>too large</html>");
    const err = await big;
    expect(err.status).toBe(413);
    expect(err.detail).not.toContain("<html>");
  });

  it("signs out on a 401 for the current credential only", async () => {
    const sent = installXhr();
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    setToken("tok");
    const first = failure(upload("/profile/cv", file()));
    sent[0].answer(401, { detail: "no" });
    await first;
    expect(handler).toHaveBeenCalledTimes(1);
    const second = failure(upload("/profile/cv", file()));
    setToken("other");
    sent[1].answer(401, { detail: "no" });
    await second;
    expect(handler).toHaveBeenCalledTimes(1);
  });
});

describe("download", () => {
  let saved;
  const stubBrowser = () => {
    saved = [];
    URL.createObjectURL = vi.fn(() => "blob:one");
    URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function () {
      saved.push([this.getAttribute("href"), this.download]);
    });
  };
  afterEach(() => {
    delete URL.createObjectURL;
    delete URL.revokeObjectURL;
  });

  it("fetches with the bearer and saves under the given name", async () => {
    stubBrowser();
    mockApi({ "GET /me/export": () => reply(200, "zip") });
    setToken("tok");
    await download("/me/export", "data.zip");
    expect(headersOf()).toEqual({ authorization: "Bearer tok" });
    expect(saved).toEqual([["blob:one", "data.zip"]]);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:one");
  });

  it("saves nothing when the server refuses", async () => {
    stubBrowser();
    mockApi({ "GET /me/export": () => reply(413, { detail: "too large to build" }) });
    const err = await failure(download("/me/export", "data.zip"));
    expect(err.detail).toBe("too large to build");
    expect(saved).toEqual([]);
  });

  it("signs out on a 401", async () => {
    mockApi({ "GET /me/export": () => reply(401, { detail: "no" }) });
    const handler = vi.fn();
    setToken("tok");
    setUnauthorizedHandler(handler);
    await failure(download("/me/export", "data.zip"));
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it("is status 0 when the server cannot be reached", async () => {
    mockApi({ "GET /me/export": () => { throw new TypeError("x"); } });
    expect((await failure(download("/me/export", "d.zip"))).status).toBe(0);
  });
});

describe("openEvents", () => {
  const key = "POST /runs/r%201/stream-ticket";

  it("connects with a single-use ticket, never the credential", async () => {
    const streams = installEventSource();
    const api = mockApi({ [key]: { ticket: "a b+", expires_in: 60 } });
    setToken("secret-token");
    const onEvent = vi.fn();
    openEvents("r 1", onEvent, vi.fn());
    await tick();
    expect(api.calls[0].auth).toBe("Bearer secret-token");
    expect(streams[0].url).toBe("/api/runs/r%201/events?ticket=a%20b%2B");
    streams[0].send({ type: "node_done" });
    expect(onEvent).toHaveBeenCalledWith({ type: "node_done" });
  });

  it("closes a dropped stream and reports it with no error", async () => {
    const streams = installEventSource();
    mockApi({ [key]: { ticket: "t" } });
    const onEnd = vi.fn();
    openEvents("r 1", vi.fn(), onEnd);
    await tick();
    streams[0].fail();
    expect(streams[0].closed).toBe(true);
    expect(onEnd).toHaveBeenCalledWith();
    expect(streams.length).toBe(1);
  });

  it("opens nothing when closed before the ticket arrives", async () => {
    const streams = installEventSource();
    const ticket = deferred();
    mockApi({ [key]: () => ticket.promise });
    const onEnd = vi.fn();
    const close = openEvents("r 1", vi.fn(), onEnd);
    close();
    ticket.resolve({ ticket: "t" });
    await tick();
    expect(streams.length).toBe(0);
    expect(onEnd).not.toHaveBeenCalled();
  });

  it("says nothing about an end after the caller closed it", async () => {
    const streams = installEventSource();
    mockApi({ [key]: { ticket: "t" } });
    const onEnd = vi.fn();
    const close = openEvents("r 1", vi.fn(), onEnd);
    await tick();
    close();
    expect(streams[0].closed).toBe(true);
    streams[0].fail();
    expect(onEnd).not.toHaveBeenCalled();
  });

  it("hands a refused ticket to onEnd, with no fallback to a token in the URL", async () => {
    const streams = installEventSource();
    mockApi({ [key]: () => reply(429, { detail: "slow", retry_after: 12 }) });
    const onEnd = vi.fn();
    openEvents("r 1", vi.fn(), onEnd);
    await tick();
    expect(streams.length).toBe(0);
    expect(onEnd.mock.calls[0][0].status).toBe(429);
    expect(onEnd.mock.calls[0][0].retryAfter).toBe(12);
  });
});

describe("roles and policy", () => {
  const admin = { role: "admin" };
  const user = { role: "user" };

  it("lets only an admin start a live run", () => {
    expect(canRunLive(admin)).toBe(true);
    expect(canRunLive(user)).toBe(false);
    expect(canRunLive(null)).toBe(false);
  });

  it("counts runs for nobody while live is admin only", () => {
    expect(countsRuns(admin)).toBe(false);
    expect(countsRuns(user)).toBe(false);
  });

  it.each([
    [user, "live", true, true],
    [user, "demo", true, false],
    [admin, "live", true, false],
    [admin, "live", undefined, false],
    [admin, "live", false, true],
    [admin, "demo", false, false],
  ])("says whether a stop costs a run: %o %s mine=%s", (who, mode, mine, expected) => {
    expect(stopCostsARun(who, mode, mine)).toBe(expected);
  });

  it("counts characters as the server does", () => {
    expect(length("😀ab")).toBe(3);
    expect([POLICY.password_min, POLICY.password_max, POLICY.name_max]).toEqual([10, 128, 64]);
  });
});

describe("sign-out hooks", () => {
  it("hands each hook the ending credential and waits for all, failures included", async () => {
    const slow = deferred();
    const a = vi.fn(async () => { throw new Error("nope"); });
    const b = vi.fn(() => slow.promise);
    const offA = onSignOut(a);
    const offB = onSignOut(b);
    let settled = false;
    const done = runSignOutHooks("cred").then(() => { settled = true; });
    expect(a).toHaveBeenCalledWith("cred");
    expect(b).toHaveBeenCalledWith("cred");
    await tick();
    expect(settled).toBe(false);
    slow.resolve();
    await done;
    offA();
    offB();
  });

  it("gives up on a hung hook after the cap", async () => {
    vi.useFakeTimers();
    const off = onSignOut(() => new Promise(() => {}));
    let settled = false;
    runSignOutHooks("cred").then(() => { settled = true; });
    await vi.advanceTimersByTimeAsync(2999);
    expect(settled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(settled).toBe(true);
    off();
  });

  it("drops a hook that unsubscribed", async () => {
    const hook = vi.fn();
    onSignOut(hook)();
    await runSignOutHooks("cred");
    expect(hook).not.toHaveBeenCalled();
  });
});

describe("shown tokens", () => {
  afterEach(() => clearLostNames());

  it("holds names while on screen and asks before a reload", () => {
    const hook = renderHook(({ names }) => useShownSecret(names), { initialProps: { names: ["bob"] } });
    expect(hasShownSecret()).toBe(true);
    expect(unloadIsBlocked()).toBe(true);
    const first = shownBatch();
    expect(first).toBeGreaterThan(0);
    hook.rerender({ names: ["bob"] });
    expect(shownBatch()).toBe(first);
    hook.rerender({ names: ["bob", "carol"] });
    expect(shownBatch()).not.toBe(first);
    hook.unmount();
    expect(hasShownSecret()).toBe(false);
    expect(shownBatch()).toBe(0);
    expect(unloadIsBlocked()).toBe(false);
  });

  it("holds nothing for an empty list", () => {
    renderHook(() => useShownSecret([]));
    expect(hasShownSecret()).toBe(false);
  });

  it("remembers whose token was lost, once each, until cleared", () => {
    const hook = renderHook(() => useShownSecret(["bob"]));
    keepLostNames();
    keepLostNames();
    hook.unmount();
    expect(peekLostNames()).toEqual(["bob"]);
    expect(peekLostNames()).toEqual(["bob"]);
    clearLostNames();
    expect(peekLostNames()).toEqual([]);
  });
});

describe("unsaved edits", () => {
  it("holds each holder's text on its own", () => {
    const one = renderHook(() => useUnsavedEdit("first"));
    const two = renderHook(() => useUnsavedEdit(["second", "third"]));
    expect(unsavedEditTexts()).toEqual(["first", "second", "third"]);
    one.unmount();
    expect(unsavedEditTexts()).toEqual(["second", "third"]);
    expect(unloadIsBlocked()).toBe(true);
    two.unmount();
    expect(hasUnsavedEdit()).toBe(false);
    expect(unloadIsBlocked()).toBe(false);
  });

  it.each([[null], [""], [[]]])("holds nothing for %j", (value) => {
    renderHook(() => useUnsavedEdit(value));
    expect(hasUnsavedEdit()).toBe(false);
    expect(unloadIsBlocked()).toBe(false);
  });

  it("follows the text as it changes and releases it", () => {
    const hook = renderHook(({ text }) => useUnsavedEdit(text), { initialProps: { text: "a" } });
    hook.rerender({ text: "ab" });
    expect(unsavedEditTexts()).toEqual(["ab"]);
    hook.rerender({ text: null });
    expect(unsavedEditTexts()).toEqual([]);
  });
});

describe("copyText", () => {
  afterEach(() => {
    delete navigator.clipboard;
    delete document.execCommand;
  });
  const clipboard = (writeText) =>
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

  it("uses the clipboard API when it works", async () => {
    const write = vi.fn(async () => {});
    clipboard(write);
    document.execCommand = vi.fn();
    expect(await copyText("hello")).toBe(true);
    expect(write).toHaveBeenCalledWith("hello");
    expect(document.execCommand).not.toHaveBeenCalled();
  });

  it.each([["absent", false], ["refused", true]])("falls back when the API is %s", async (_, present) => {
    if (present) clipboard(async () => { throw new Error("denied"); });
    let copied;
    document.execCommand = vi.fn(() => {
      copied = document.querySelector("textarea").value;
      return true;
    });
    expect(await copyText("hello")).toBe(true);
    expect(copied).toBe("hello");
    expect(document.querySelector("textarea")).toBe(null);
  });

  it("says false when both ways fail", async () => {
    document.execCommand = vi.fn(() => false);
    expect(await copyText("x")).toBe(false);
  });

  it("leaves nothing in the page when the fallback throws", async () => {
    document.execCommand = vi.fn(() => { throw new Error("not allowed"); });
    expect(await copyText("secret-token")).toBe(false);
    expect(document.querySelector("textarea")).toBe(null);
  });
});

describe("useFetch", () => {
  const mount = (props) =>
    renderHook((p) => useFetch(p.path, { active: p.active, once: p.once }), { initialProps: props });

  it("fetches once, on first becoming active", async () => {
    const api = mockApi({ "GET /a": { n: 1 } });
    const hook = mount({ path: "/a", active: false, once: true });
    expect(api.calls.length).toBe(0);
    hook.rerender({ path: "/a", active: true, once: true });
    await tick();
    expect(hook.result.current.data).toEqual({ n: 1 });
    hook.rerender({ path: "/a", active: false, once: true });
    hook.rerender({ path: "/a", active: true, once: true });
    await tick();
    expect(api.calls.length).toBe(1);
    act(() => hook.result.current.reload());
    await tick();
    expect(api.calls.length).toBe(2);
  });

  it("refetches on every activation when once is off", async () => {
    const api = mockApi({ "GET /a": {} });
    const hook = mount({ path: "/a", active: true, once: false });
    await tick();
    hook.rerender({ path: "/a", active: false, once: false });
    hook.rerender({ path: "/a", active: true, once: false });
    await tick();
    expect(api.calls.length).toBe(2);
  });

  it("shows a failure and tries again next time", async () => {
    const api = mockApi({ "GET /a": () => reply(500, { detail: "boom" }) });
    const hook = mount({ path: "/a", active: true, once: true });
    await tick();
    expect(hook.result.current.error.status).toBe(500);
    expect(hook.result.current.loading).toBe(false);
    api.on("GET /a", { ok: 1 });
    hook.rerender({ path: "/a", active: false, once: true });
    hook.rerender({ path: "/a", active: true, once: true });
    await tick();
    expect(hook.result.current.data).toEqual({ ok: 1 });
    expect(hook.result.current.error).toBe(null);
  });

  it("drops a reply for a path it has left", async () => {
    const slow = deferred();
    mockApi({ "GET /a": () => slow.promise, "GET /b": { from: "b" } });
    const hook = mount({ path: "/a", active: true, once: false });
    hook.rerender({ path: "/b", active: true, once: false });
    await tick();
    slow.resolve({ from: "a" });
    await tick();
    expect(hook.result.current.data).toEqual({ from: "b" });
  });
});

describe("usePaged", () => {
  const rows = (n, from = 0) => Array.from({ length: n }, (_, i) => from + i);
  const mount = (fetchPage, props = { filters: "a", active: true }) =>
    renderHook((p) => usePaged(fetchPage, p.filters, p.active), { initialProps: props });

  it("waits to be active, then loads the first page of 50", async () => {
    const fetchPage = vi.fn(async () => ({ rows: [1], total: 1, next: null }));
    const hook = mount(fetchPage, { filters: "a", active: false });
    expect(fetchPage).not.toHaveBeenCalled();
    hook.rerender({ filters: "a", active: true });
    await tick();
    expect(fetchPage).toHaveBeenCalledWith(undefined, 50);
    expect(hook.result.current.rows).toEqual([1]);
    expect(hook.result.current.total).toBe(1);
    act(() => hook.result.current.more());
    expect(fetchPage).toHaveBeenCalledTimes(1);
  });

  it("appends the next page and reloads as many rows as are shown, up to 200", async () => {
    const fetchPage = vi.fn(async (cursor) =>
      cursor ? { rows: rows(50, 50), next: "c2" } : { rows: rows(50), next: "c1" }
    );
    const hook = mount(fetchPage);
    await tick();
    act(() => hook.result.current.more());
    await tick();
    expect(fetchPage).toHaveBeenLastCalledWith("c1", 50);
    expect(hook.result.current.rows.length).toBe(100);
    fetchPage.mockImplementation(async () => ({ rows: rows(250), next: null }));
    act(() => hook.result.current.reload());
    expect(fetchPage).toHaveBeenLastCalledWith(undefined, 100);
    await tick();
    act(() => hook.result.current.reload());
    expect(fetchPage).toHaveBeenLastCalledWith(undefined, 200);
    await tick();
  });

  it("does not ask for more while a page is loading", async () => {
    const second = deferred();
    const fetchPage = vi.fn(async (cursor) => (cursor ? second.promise : { rows: [1], next: "c1" }));
    const hook = mount(fetchPage);
    await tick();
    act(() => hook.result.current.more());
    act(() => hook.result.current.more());
    expect(fetchPage).toHaveBeenCalledTimes(2);
    second.resolve({ rows: [2], next: null });
    await tick();
    expect(hook.result.current.rows).toEqual([1, 2]);
  });

  it("keeps the rows when a page fails and retries that page", async () => {
    let fail = true;
    const fetchPage = vi.fn(async (cursor) => {
      if (!cursor) return { rows: [1], next: "c1" };
      if (fail) throw new ApiError(0, "down");
      return { rows: [2], next: null };
    });
    const hook = mount(fetchPage);
    await tick();
    act(() => hook.result.current.more());
    await tick();
    expect(hook.result.current.error.status).toBe(0);
    expect(hook.result.current.rows).toEqual([1]);
    fail = false;
    act(() => hook.result.current.retry());
    await tick();
    expect(fetchPage).toHaveBeenLastCalledWith("c1", 50);
    expect(hook.result.current.rows).toEqual([1, 2]);
    expect(hook.result.current.error).toBe(null);
  });

  it("starts again when the filters change and drops the older reply", async () => {
    const old = deferred();
    const fetchPage = vi.fn(() => old.promise);
    const hook = mount(fetchPage);
    fetchPage.mockImplementation(async () => ({ rows: ["new"], next: null }));
    hook.rerender({ filters: "b", active: true });
    await tick();
    old.resolve({ rows: ["old"], next: "x" });
    await tick();
    expect(hook.result.current.rows).toEqual(["new"]);
    expect(hook.result.current.next).toBe(null);
    expect(fetchPage).toHaveBeenLastCalledWith(undefined, 50);
  });
});

describe("useAdminSummary", () => {
  const counts = { requests: { pending_signup: 2, pending_topup: 1 } };
  const pass = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

  it("asks nothing for a user", async () => {
    const api = mockApi({});
    const hook = renderHook(() => useAdminSummary(false));
    act(() => hook.result.current.reload());
    await tick();
    expect(api.calls.length).toBe(0);
  });

  it("polls once a minute and keeps the last counts through a failure", async () => {
    vi.useFakeTimers();
    const api = mockApi({ "GET /admin/summary": counts });
    const hook = renderHook(() => useAdminSummary(true));
    await pass(0);
    expect(hook.result.current.summary).toEqual(counts);
    await pass(59999);
    expect(api.calls.length).toBe(1);
    api.on("GET /admin/summary", () => reply(500, { detail: "boom" }));
    await pass(1);
    expect(api.calls.length).toBe(2);
    expect(hook.result.current.summary).toEqual(counts);
    expect(hook.result.current.error.status).toBe(500);
  });

  it("forgets the counts and stops polling when no longer an admin", async () => {
    vi.useFakeTimers();
    const api = mockApi({ "GET /admin/summary": counts });
    const hook = renderHook(({ on }) => useAdminSummary(on), { initialProps: { on: true } });
    await pass(0);
    hook.rerender({ on: false });
    expect(hook.result.current.summary).toBe(null);
    await pass(120000);
    expect(api.calls.length).toBe(1);
  });

  it.each([
    [null, 0],
    [{}, 0],
    [{ requests: { pending_signup: 2 } }, 2],
    [counts, 3],
  ])("counts the requests waiting in %j", (summary, n) => {
    expect(waitingCount(summary)).toBe(n);
  });
});

describe("copy functions", () => {
  it.each([
    [undefined, "a little"],
    [0, "a little"],
    [-5, "a little"],
    [1, "1 second,"],
    [1.2, "2 seconds"],
    [119, "119 seconds"],
    [120, "2 minutes"],
    [121, "3 minutes"],
  ])("words a %s second wait", (seconds, words) => {
    expect(copy.loginThrottled(seconds)).toContain(words);
    expect(copy.tooManyAttempts(seconds)).toContain(words.replace(",", ""));
    expect(copy.streamRefused(seconds)).toContain(words.replace(",", ""));
  });

  it("states the redo budget only when both numbers are known", () => {
    expect(copy.redoState(1, 3)).toBe(2);
    expect(copy.redoState(4, 3)).toBe(0);
    expect(copy.redoState(undefined, 3)).toBe(null);
    expect(copy.redoState(1, undefined)).toBe(null);
    expect(copy.GATE_REDOS_LEFT(1)).toContain("1 redo left");
    expect(copy.GATE_REDOS_LEFT(2)).toContain("2 redos left");
  });

  it("warns at the character limit only", () => {
    const under = copy.charCount(5, 10);
    expect(under).toBe("5 / 10 characters");
    expect(copy.charCount(10, 10).startsWith("10 / 10 characters")).toBe(true);
    expect(copy.charCount(10, 10).length).toBeGreaterThan("10 / 10 characters".length);
  });

  it.each([
    [{ interrupted: true, lost: true }, copy.RUNS_INTERRUPTED, "warn"],
    [{ lost: true, completed: true }, copy.RUNS_LOST, "warn"],
    [{ completed: true }, "complete", "ok"],
    [{ outcome: "done" }, "complete", "ok"],
    [{ outcome: "error" }, copy.RUNS_FAILED, "bad"],
    [{ outcome: null, running: true }, copy.RUNS_IN_PROGRESS, "warn"],
    [{ outcome: null, running: false }, copy.RUNS_ENDED_UNEXPECTEDLY, "warn"],
    [{ outcome: null }, copy.RUNS_UNFINISHED, "warn"],
    [{ outcome: "stopped" }, "stopped", "bad"],
    [{}, "stopped", "bad"],
  ])("words the outcome of %j", (row, text, tone) => {
    expect(copy.runOutcome(row)).toEqual({ text, tone });
  });

  it("never reads an unknown total as a number of runs used", () => {
    expect(copy.runsUsedText(5, 2)).toBe("3 used of 5");
    expect(copy.runsUsedText(undefined, 2)).toBe(null);
    expect(copy.runsUsedText(null, null)).toBe(null);
    expect(copy.runsUsedText(2, 5)).toBe(null);
    expect(copy.runsLeftText(null)).toBe("no run limit");
    expect(copy.runsLeftText(1)).toBe("1 run left");
    expect(copy.runsLeftText(0)).toBe("0 runs left");
  });

  it.each([
    ["1", undefined, true],
    ["50", undefined, true],
    ["0", undefined, false],
    ["51", undefined, false],
    ["1.5", undefined, false],
    ["", undefined, false],
    ["abc", undefined, false],
    ["60", 100, true],
    ["6", 5, false],
  ])("checks a grant of %j against %s", (text, max, ok) => {
    expect(copy.runsProblem(text, max) === null).toBe(ok);
  });

  it("agrees singular and plural", () => {
    expect(copy.waitingBanner(1)).toContain("1 request is");
    expect(copy.waitingBanner(2)).toContain("2 requests are");
    expect(copy.waitingRequests(1)).toBe("1 run request waiting");
    expect(copy.sameNamePending(1)).toContain("sign-up uses");
    expect(copy.sameNamePending(2)).toContain("sign-ups use ");
    expect(copy.topupStillOpen(1)).toContain("run request is");
    expect(copy.topupStillOpen(3)).toContain("3 run requests are");
  });

  it("says what each console action ends, only when it applies", () => {
    const signup = copy.rejectConfirm({ identifier: "bob", has_password: true });
    expect(signup).toContain("sign-up");
    expect(signup).toContain("discarded");
    const topup = copy.rejectConfirm({ identifier: "bob", kind: "topup" });
    expect(topup).toContain("more runs");
    expect(topup).not.toContain("discarded");
    expect(copy.issueForConfirm("bob", false)).not.toContain("password");
    expect(copy.issueForConfirm("bob", true)).toContain("password");
    expect(copy.issueForConfirm("bob", false, 2)).toContain("waiting run request");
    expect(copy.approvedTopup("bob")).not.toContain("remaining");
    expect(copy.approvedTopup("bob", 4)).toContain("4 remaining");
    expect(copy.grantConfirm("bob", "")).toContain("…");
  });
});
