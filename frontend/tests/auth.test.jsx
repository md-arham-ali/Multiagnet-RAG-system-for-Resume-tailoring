// Sign-in, boot, ending sessions, other tabs, the kept CV edit, the header and
// the App's view routing. The heavy views are stubbed; AuthContext, LoginScreen,
// Header, Sidebar and SalvagedEdit are real.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import App from "../src/App.jsx";
import { AuthProvider, useAuth, accountKey } from "../src/AuthContext.jsx";
import { get } from "../src/api.js";
import { onSignOut } from "../src/signOut.js";
import { useShownSecret, clearLostNames, peekLostNames } from "../src/shownSecret.js";
import * as copy from "../src/copy.js";
import { mockApi, reply, deferred } from "./helpers.js";

// createElement, not JSX: these factories run before this file's imports settle.
vi.mock("../src/components/PipelineView.jsx", async () => {
  const React = await import("react");
  const { useUnsavedEdit } = await import("../src/unsavedEdit.js");
  return {
    default: ({ resumeRequest, active, deletedAccounts }) => {
      const [text, setText] = React.useState("");
      useUnsavedEdit(text);
      return React.createElement(
        "div",
        {
          "data-testid": "view-pipeline",
          "data-active": String(active),
          "data-resume": JSON.stringify(resumeRequest),
          "data-deleted": String(deletedAccounts),
        },
        React.createElement("textarea", {
          "data-testid": "draft",
          value: text,
          onChange: (e) => setText(e.target.value),
        })
      );
    },
  };
});
vi.mock("../src/components/KnowledgeBase.jsx", async () => {
  const React = await import("react");
  return {
    default: ({ deletedAccounts }) =>
      React.createElement("div", { "data-testid": "view-kb", "data-deleted": String(deletedAccounts) }),
  };
});
vi.mock("../src/components/BuildProfile.jsx", async () => {
  const React = await import("react");
  return {
    default: ({ deletedAccounts, deletedId }) =>
      React.createElement("div", {
        "data-testid": "view-build",
        "data-deleted": String(deletedAccounts),
        "data-id": String(deletedId),
      }),
  };
});
vi.mock("../src/components/RunsView.jsx", async () => {
  const React = await import("react");
  return {
    default: ({ onResume, deletedAccounts }) =>
      React.createElement(
        "div",
        { "data-testid": "view-runs", "data-deleted": String(deletedAccounts) },
        React.createElement("button", { onClick: () => onResume("r7", "live", true) }, "stub resume")
      ),
  };
});
vi.mock("../src/components/Account.jsx", async () => {
  const React = await import("react");
  return { default: () => React.createElement("div", { "data-testid": "view-account" }) };
});
vi.mock("../src/components/SettingsView.jsx", async () => {
  const React = await import("react");
  return {
    default: () => {
      if (globalThis.__settingsThrows) throw new Error("settings broke");
      return React.createElement("div", { "data-testid": "view-settings" });
    },
  };
});
vi.mock("../src/components/AdminPanel.jsx", async () => {
  const React = await import("react");
  return {
    default: ({ onAccountDeleted }) =>
      React.createElement(
        "div",
        { "data-testid": "view-admin" },
        React.createElement("button", { onClick: () => onAccountDeleted("u9") }, "stub delete account")
      ),
  };
});

const USER = { role: "user", identifier: "alice", token_id: "t1", profile_id: "p1", runs_remaining: 3 };
const BOB = { role: "user", identifier: "bob", token_id: "t2", profile_id: "p2", runs_remaining: 3 };
const ADMIN = { role: "admin", identifier: "root", profile_id: "p-__admin__" };
const ADMIN_TOKEN = { role: "admin", identifier: "admin", profile_id: "p-__admin__" };

// /auth/me answers by the bearer it was sent.
function server(accounts = {}, routes = {}) {
  return mockApi({
    "GET /auth/me": (call) => accounts[call.auth?.replace("Bearer ", "")] ?? reply(401, { detail: "no" }),
    "GET /health": {},
    "GET /profile/cv": { cv: null },
    "GET /admin/summary": { requests: { pending_signup: 2, pending_topup: 1 } },
    "GET /user/policy": {},
    "POST /user/logout": {},
    "POST /admin/logout": {},
    ...routes,
  });
}

function store(token, kind) {
  localStorage.setItem("agentic.token", token);
  if (kind) localStorage.setItem("agentic.session_kind", kind);
}
const stored = () => localStorage.getItem("agentic.token");
const storedKind = () => localStorage.getItem("agentic.session_kind");

const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const otherTab = async (key = "agentic.token") => {
  act(() => { window.dispatchEvent(new StorageEvent("storage", { key })); });
  await tick();
};
// Any ordinary request that comes back 401: the session has ended.
async function sessionDies(api) {
  api.on("GET /runs", () => reply(401, { detail: "no" }));
  await act(async () => { await get("/runs").catch(() => {}); });
}
const unloadIsBlocked = () => {
  const e = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(e);
  return e.defaultPrevented;
};

const change = (element, value) => fireEvent.change(element, { target: { value } });
const click = (element) => fireEvent.click(element);
const button = (name) => screen.getByRole("button", { name });
const signedInScreen = () => screen.findByRole("button", { name: /Home/ });
const openMenu = () => click(document.querySelector('button[aria-haspopup="menu"]'));
const logOut = () => {
  openMenu();
  click(screen.getByRole("menuitem", { name: "Log out" }));
};
const page = () => document.body.textContent;
const panel = (id) => screen.getByTestId(`view-${id}`);
const shown = (id) => panel(id).parentElement.className !== "hidden";
const nav = (label) => click(screen.getByRole("button", { name: new RegExp(`^${label}`) }));

async function fillSignIn(name, password) {
  change(screen.getByLabelText("Name"), name);
  change(screen.getByLabelText("Password"), password);
  click(button("Sign in"));
}

afterEach(() => {
  clearLostNames();
  delete globalThis.__settingsThrows;
});

async function mountAuth() {
  const ref = {};
  function Probe() {
    ref.auth = useAuth();
    return null;
  }
  render(<AuthProvider><Probe /></AuthProvider>);
  await waitFor(() => expect(ref.auth.ready).toBe(true));
  return ref;
}

describe("accountKey", () => {
  it("tells users apart by profile and admins by name", () => {
    expect(accountKey(null)).toBe(null);
    expect(accountKey(USER)).toBe("p1");
    expect(accountKey({ ...USER, token_id: "t9" })).toBe("p1");
    expect(accountKey({ role: "user", identifier: "x", token_id: "t3" })).toBe("t3");
    expect(accountKey({ role: "user", identifier: "x" })).toBe("x");
    expect(accountKey(ADMIN)).toBe("admin:root");
    expect(accountKey({ ...ADMIN, identifier: "eve" })).not.toBe(accountKey(ADMIN));
  });
});

describe("boot", () => {
  it("shows the sign-in screen with no banner when nothing is stored", async () => {
    const api = server();
    render(<App />);
    await screen.findByLabelText("Name");
    expect(api.sent("GET", "/auth/me")[0].auth).toBe(null);
    for (const sentence of Object.values(copy.SESSION_ENDED)) expect(page()).not.toContain(sentence);
  });

  it("restores a stored sign-in", async () => {
    server({ tok: USER });
    store("tok", "user");
    render(<App />);
    await signedInScreen();
    expect(stored()).toBe("tok");
    expect(storedKind()).toBe("user");
  });

  it("records that a stored admin without the password kind used the admin token", async () => {
    server({ tok: ADMIN_TOKEN });
    store("tok");
    render(<App />);
    await signedInScreen();
    expect(storedKind()).toBe("admin_token");
  });

  it("reads the old admin flag as an admin password session and rewrites it", async () => {
    server({ sess: ADMIN });
    store("sess");
    localStorage.setItem("agentic.admin_session", "1");
    render(<App />);
    await signedInScreen();
    expect(storedKind()).toBe("admin");
    expect(localStorage.getItem("agentic.admin_session")).toBe(null);
  });

  it.each([
    ["user", "user", "Name"],
    ["admin", "admin", "Admin username"],
    ["admin_token", "admin", "Admin username"],
    [null, "token", "Access token"],
  ])("drops a refused %s credential and opens its form", async (kind, wording, field) => {
    server();
    store("dead", kind);
    render(<App />);
    await screen.findByLabelText(field);
    expect(page()).toContain(copy.SESSION_ENDED[wording]);
    expect(stored()).toBe(null);
    expect(storedKind()).toBe(null);
  });

  it.each([
    [() => reply(404, { detail: "Not Found" }), "/api/auth/me returned 404"],
    [() => reply(500, { detail: "boom" }), "500 boom"],
    [() => { throw new TypeError("x"); }, "Is the bridge running"],
  ])("keeps the credential when the server cannot say (%#)", async (answer, words) => {
    const api = server({ tok: USER }, { "GET /auth/me": answer });
    store("tok", "user");
    render(<App />);
    await screen.findByText("Retry");
    expect(page()).toContain(words);
    expect(stored()).toBe("tok");
    api.on("GET /auth/me", USER);
    click(button("Retry"));
    await signedInScreen();
  });

  it("does not write over a sign-in another tab made while boot was checking", async () => {
    const first = deferred();
    server({}, {
      "GET /auth/me": (call) => (call.auth === "Bearer a" ? first.promise : BOB),
    });
    store("a", "user");
    const ref = {};
    function Probe() {
      ref.auth = useAuth();
      return null;
    }
    render(<AuthProvider><Probe /></AuthProvider>);
    store("b", "user");
    await act(async () => { first.resolve(USER); });
    await waitFor(() => expect(ref.auth.ended?.detail).toBe(copy.SIGNED_IN_ELSEWHERE));
    expect(ref.auth.identity).toBe(null);
    expect(stored()).toBe("b");
  });
});

describe("password sign-in", () => {
  it("signs in with the trimmed name and stores the session", async () => {
    const api = server({ sess: USER }, { "POST /user/login": { session: "sess", identity: USER } });
    render(<App />);
    await screen.findByLabelText("Name");
    expect(button("Sign in").disabled).toBe(true);
    await fillSignIn("  alice ", "pw with spaces ");
    await signedInScreen();
    expect(api.sent("POST", "/user/login")[0].body).toEqual({ identifier: "alice", password: "pw with spaces " });
    expect(stored()).toBe("sess");
    expect(storedKind()).toBe("user");
    await waitFor(() => expect(api.sent("GET", "/profile/cv")[0]?.auth).toBe("Bearer sess"));
  });

  it("sends one request however often the form is submitted", async () => {
    const answer = deferred();
    const api = server({}, { "POST /user/login": () => answer.promise });
    render(<App />);
    await screen.findByLabelText("Name");
    await fillSignIn("alice", "pw");
    fireEvent.submit(document.querySelector("form"));
    expect(api.sent("POST", "/user/login").length).toBe(1);
    expect(button("checking…").disabled).toBe(true);
    await act(async () => { answer.resolve(reply(401, { detail: "no" })); });
  });

  it.each([
    [() => reply(401, { detail: "server's own refusal" }), "server's own refusal"],
    [() => reply(401), copy.WRONG_NAME_OR_PASSWORD],
    [() => reply(429, { detail: "x", retry_after: 30 }), copy.loginThrottled(30)],
    [() => reply(404, { detail: "Not Found" }), copy.SIGN_IN_NOT_OFFERED],
    [() => { throw new TypeError("x"); }, copy.SIGN_IN_UNREACHABLE],
    [() => reply(503, { detail: "accounts are unavailable" }), "accounts are unavailable"],
  ])("says why it failed (%#)", async (answer, words) => {
    server({}, { "POST /user/login": answer });
    render(<App />);
    await screen.findByLabelText("Name");
    await fillSignIn("alice", "pw");
    await waitFor(() => expect(page()).toContain(words));
    expect(stored()).toBe(null);
    expect(page()).not.toContain(copy.SESSION_ENDED.user);
  });

  it("still signs in when browser storage throws", async () => {
    for (const method of ["getItem", "setItem", "removeItem"])
      vi.spyOn(Storage.prototype, method).mockImplementation(() => {
        throw new Error("blocked");
      });
    server({}, { "POST /user/login": { session: "sess", identity: USER } });
    render(<App />);
    await screen.findByLabelText("Name");
    await fillSignIn("alice", "pw");
    await signedInScreen();
  });

  it("never cuts a pasted password", async () => {
    server();
    render(<App />);
    const box = await screen.findByLabelText("Password");
    expect(box.getAttribute("maxlength")).toBe(null);
  });
});

describe("admin and token sign-in", () => {
  it("signs an admin in from the login reply alone", async () => {
    const api = server({}, { "POST /admin/login": { session: "asess", identity: ADMIN } });
    render(<App />);
    await screen.findByLabelText("Name");
    click(button("admin sign-in"));
    change(screen.getByLabelText("Admin username"), " root ");
    change(screen.getByLabelText("Password"), "pw");
    click(button("Sign in as admin"));
    await signedInScreen();
    expect(api.sent("POST", "/admin/login")[0].body).toEqual({ username: "root", password: "pw" });
    expect(api.sent("GET", "/auth/me").length).toBe(1); // boot only
    expect(storedKind()).toBe("admin");
  });

  it("sends a pasted token in the body only", async () => {
    const api = server({}, { "POST /auth/login": USER });
    render(<App />);
    await screen.findByLabelText("Name");
    click(button("sign in with an access token"));
    change(screen.getByLabelText("Access token"), "  my-token \n");
    click(button("Sign in"));
    await signedInScreen();
    const call = api.sent("POST", "/auth/login")[0];
    expect(call.body).toEqual({ token: "my-token" });
    expect(call.auth).toBe(null);
    expect(stored()).toBe("my-token");
    expect(storedKind()).toBe(null);
  });

  it("has one sentence for a refused token", async () => {
    server({}, { "POST /auth/login": () => reply(401, { detail: "something else" }) });
    render(<App />);
    await screen.findByLabelText("Name");
    click(button("sign in with an access token"));
    change(screen.getByLabelText("Access token"), "bad");
    click(button("Sign in"));
    await screen.findByText(copy.TOKEN_REFUSED);
  });

  it("clears the password and the error when the form changes", async () => {
    server({}, { "POST /user/login": () => reply(401, { detail: "refused here" }) });
    render(<App />);
    await screen.findByLabelText("Name");
    await fillSignIn("alice", "pw");
    await screen.findByText("refused here");
    click(button("admin sign-in"));
    expect(screen.queryByText("refused here")).toBe(null);
    expect(screen.getByLabelText("Password").value).toBe("");
  });
});

describe("create account", () => {
  async function openCreate(routes = {}) {
    const api = server({}, routes);
    render(<App />);
    await screen.findByLabelText("Name");
    click(button("no account? create one"));
    await tick();
    return api;
  }
  function fill(name, password, again = password, note = "") {
    const form = document.querySelector("form");
    const [first, second] = form.querySelectorAll('input[type="password"]');
    change(form.querySelector('input[autocomplete="username"]'), name);
    change(first, password);
    change(second, again);
    change(form.querySelector("textarea"), note);
    click(button("Create account"));
  }

  it.each([
    ["alice", "short", "short", copy.passwordTooShort(10)],
    ["alice", "x".repeat(129), "x".repeat(129), copy.passwordTooLong(128)],
    ["n".repeat(65), "long enough pw", "long enough pw", copy.nameTooLong(64)],
    ["alice", "long enough pw", "long enough pX", copy.PASSWORDS_DIFFER],
  ])("checks the rules before sending (%#)", async (name, password, again, words) => {
    const api = await openCreate();
    fill(name, password, again);
    await screen.findByText(words);
    expect(api.sent("POST", "/user/register").length).toBe(0);
  });

  it("uses the server's limits", async () => {
    await openCreate({ "GET /user/policy": { password_min: 14 } });
    fill("alice", "thirteenchars");
    await screen.findByText(copy.passwordTooShort(14));
  });

  it("asks for an account without signing in", async () => {
    const api = await openCreate({ "POST /user/register": { status: "pending" } });
    fill(" alice ", "long enough pw", "long enough pw", " let me in ");
    await screen.findByText(copy.SIGN_UP_SENT);
    expect(api.sent("POST", "/user/register")[0].body).toEqual({
      identifier: "alice", password: "long enough pw", note: "let me in",
    });
    expect(screen.getByLabelText("Password").value).toBe("");
    expect(stored()).toBe(null);
    expect(api.sent("POST", "/user/login").length).toBe(0);
  });

  it("words a throttle for sign-up", async () => {
    await openCreate({ "POST /user/register": () => reply(429, { detail: "x", retry_after: 300 }) });
    fill("alice", "long enough pw");
    await screen.findByText(copy.tooManyAttempts(300));
  });
});

describe("log out", () => {
  it.each([
    [USER, "user", "/user/logout", "/admin/logout"],
    [USER, null, "/user/logout", "/admin/logout"],
    [ADMIN, "admin", "/admin/logout", "/user/logout"],
  ])("ends the %#th kind of session on its own route", async (who, kind, route, other) => {
    const api = server({ tok: who });
    store("tok", kind);
    render(<App />);
    await signedInScreen();
    logOut();
    expect(await screen.findByRole("button", { name: /^Sign in/ })).toBeTruthy();
    expect(stored()).toBe(null);
    await waitFor(() => expect(api.sent("POST", route).length).toBe(1));
    expect(api.sent("POST", route)[0].auth).toBe("Bearer tok");
    expect(api.sent("POST", other).length).toBe(0);
    for (const sentence of Object.values(copy.SESSION_ENDED)) expect(page()).not.toContain(sentence);
  });

  it("clears at once and tells the server after the clean-up hooks", async () => {
    const tidy = deferred();
    const hook = vi.fn(() => tidy.promise);
    const off = onSignOut(hook);
    const api = server({ tok: USER });
    store("tok", "user");
    render(<App />);
    await signedInScreen();
    logOut();
    await screen.findByLabelText("Name");
    expect(hook).toHaveBeenCalledWith("tok");
    await tick();
    expect(api.sent("POST", "/user/logout").length).toBe(0);
    await act(async () => { tidy.resolve(); });
    await waitFor(() => expect(api.sent("POST", "/user/logout").length).toBe(1));
    off();
  });

  it("stays signed out when the logout call fails", async () => {
    server({ tok: USER }, { "POST /user/logout": () => reply(500, { detail: "boom" }) });
    store("tok", "user");
    render(<App />);
    await signedInScreen();
    logOut();
    await screen.findByLabelText("Name");
    await tick();
    expect(document.querySelector("form")).toBeTruthy();
  });

  it("leaves a newer sign-in another tab stored", async () => {
    server({ a: USER, b: BOB });
    store("a", "user");
    const ref = await mountAuth();
    store("b", "user");
    await act(async () => { ref.auth.logout(); });
    expect(stored()).toBe("b");
  });
});

describe("header", () => {
  async function start(who = USER) {
    const api = server({ tok: who });
    store("tok", who.role === "admin" ? "admin" : "user");
    render(<App />);
    await signedInScreen();
    return api;
  }

  it("says who is signed in, and shows no run counter to a user", async () => {
    await start({ ...USER, runs_remaining: 0 });
    expect(screen.getByTitle("signed in")).toBeTruthy();
    openMenu();
    expect(screen.getByRole("menu").textContent).toContain("alice");
    expect(screen.getByRole("menu").textContent).not.toContain("runs remaining");
  });

  it("marks an admin", async () => {
    await start(ADMIN);
    expect(screen.getByTitle("signed in as admin")).toBeTruthy();
  });

  it("goes to Account from the menu and back with Home", async () => {
    await start();
    openMenu();
    click(screen.getByRole("menuitem", { name: "Account" }));
    expect(shown("account")).toBe(true);
    expect(screen.queryByRole("menu")).toBe(null);
    click(button(/Home/));
    expect(shown("pipeline")).toBe(true);
    expect(shown("account")).toBe(false);
  });

  it("asks before logging out over an unsaved edit", async () => {
    const api = await start();
    change(screen.getByTestId("draft"), "my edit");
    logOut();
    expect(page()).toContain(copy.UNSAVED_EDIT_LOGOUT);
    click(button("Stay"));
    expect(screen.queryByRole("menu")).toBe(null);
    expect(screen.getByTestId("draft").value).toBe("my edit");
    logOut();
    click(button("Log out anyway"));
    await screen.findByLabelText("Name");
    expect(page()).not.toContain(copy.SALVAGED_SIGN_IN);
    await waitFor(() => expect(api.sent("POST", "/user/logout").length).toBe(1));
  });

  it("asks before logging out while a new token is on screen", async () => {
    await start(ADMIN);
    renderHook(() => useShownSecret(["bob"]));
    logOut();
    expect(page()).toContain(copy.SECRET_LOGOUT);
    expect(page()).not.toContain(copy.UNSAVED_EDIT_LOGOUT);
  });
});

describe("a session that ends", () => {
  it("signs out once and says why, on the form it came from", async () => {
    const api = server({ tok: USER });
    store("tok", "user");
    render(<App />);
    await signedInScreen();
    await sessionDies(api);
    await screen.findByLabelText("Name");
    expect(page()).toContain(copy.SESSION_ENDED.user);
    expect(stored()).toBe(null);
    await sessionDies(api);
    expect(page()).toContain(copy.SESSION_ENDED.user);
    expect(api.sent("POST", "/user/logout").length).toBe(0);
  });

  it("remembers whose new token was on screen", async () => {
    const api = server({ tok: ADMIN });
    store("tok", "admin");
    render(<App />);
    await signedInScreen();
    renderHook(() => useShownSecret(["carol"]));
    await sessionDies(api);
    expect(peekLostNames()).toEqual(["carol"]);
  });
});

describe("refresh and request more", () => {
  async function signedIn(routes) {
    const api = server({ tok: USER }, routes);
    store("tok", "user");
    const ref = await mountAuth();
    return { api, ref };
  }

  it("updates the identity", async () => {
    const { api, ref } = await signedIn();
    api.on("GET /auth/me", { ...USER, runs_remaining: 9 });
    await act(() => ref.auth.refresh());
    expect(ref.auth.identity.runs_remaining).toBe(9);
  });

  it("ignores a reply that lands after signing out", async () => {
    const { api, ref } = await signedIn();
    const late = deferred();
    api.on("GET /auth/me", () => late.promise);
    let pending;
    act(() => { pending = ref.auth.refresh(); });
    act(() => ref.auth.logout());
    await act(async () => {
      late.resolve(USER);
      await pending;
    });
    expect(ref.auth.identity).toBe(null);
  });

  it("ends the session on 401 with the caller's reason", async () => {
    const { api, ref } = await signedIn();
    api.on("GET /auth/me", () => reply(401, { detail: "no" }));
    await act(() => ref.auth.refresh("locked out"));
    expect(ref.auth.identity).toBe(null);
    expect(ref.auth.ended).toEqual({ reason: "ended", kind: "user", detail: "locked out" });
  });

  it("changes nothing when the server cannot answer", async () => {
    const { api, ref } = await signedIn();
    api.on("GET /auth/me", () => reply(500, { detail: "boom" }));
    await act(() => ref.auth.refresh());
    expect(ref.auth.identity).toEqual(USER);
  });

  it("asks for more runs with a note only", async () => {
    const { api, ref } = await signedIn({ "POST /auth/request-more": {} });
    await act(() => ref.auth.requestMore("please"));
    expect(api.sent("POST", "/auth/request-more")[0].body).toEqual({ note: "please" });
  });
});

describe("another tab", () => {
  async function signedIn(extra = {}) {
    const api = server({ a: USER, a2: { ...USER, token_id: "t9" }, b: BOB, ...extra });
    store("a", "user");
    const ref = await mountAuth();
    return { api, ref };
  }

  it("signing out there signs out here, cleaning up, without touching storage", async () => {
    const hook = vi.fn();
    const off = onSignOut(hook);
    const { api, ref } = await signedIn();
    localStorage.removeItem("agentic.token");
    await otherTab();
    expect(ref.auth.identity).toBe(null);
    expect(ref.auth.ended.detail).toBe(copy.SIGNED_OUT_ELSEWHERE);
    expect(hook).toHaveBeenCalledWith("a");
    expect(api.sent("POST", "/user/logout").length).toBe(0);
    off();
  });

  it("clearing all storage counts as signing out", async () => {
    const { ref } = await signedIn();
    localStorage.clear();
    await otherTab(null);
    expect(ref.auth.identity).toBe(null);
  });

  it("swaps to a new credential of the same account", async () => {
    const { api, ref } = await signedIn();
    store("a2", "user");
    await otherTab();
    expect(ref.auth.identity.token_id).toBe("t9");
    await act(() => ref.auth.refresh());
    expect(api.sent("GET", "/auth/me").at(-1).auth).toBe("Bearer a2");
  });

  it("never switches a signed-in tab to someone else", async () => {
    const { ref } = await signedIn();
    store("b", "user");
    await otherTab();
    expect(ref.auth.identity).toBe(null);
    expect(ref.auth.ended.detail).toBe(copy.SIGNED_IN_ELSEWHERE);
    expect(stored()).toBe("b");
  });

  it("ignores a stored credential the server refuses", async () => {
    const { ref } = await signedIn();
    store("junk", "user");
    await otherTab();
    expect(ref.auth.identity).toEqual(USER);
  });

  it("drops an answer about a credential that has already been replaced again", async () => {
    const { api, ref } = await signedIn();
    const slow = deferred();
    api.on("GET /auth/me", (call) => (call.auth === "Bearer b" ? slow.promise : USER));
    store("b", "user");
    await otherTab();
    store("a", "user");
    await act(async () => { slow.resolve(BOB); });
    await tick();
    expect(ref.auth.identity).toEqual(USER);
    expect(ref.auth.ended).toBe(null);
  });

  it("ignores other keys", async () => {
    const { api, ref } = await signedIn();
    store("b", "user");
    const before = api.calls.length;
    await otherTab("something.else");
    expect(api.calls.length).toBe(before);
    expect(ref.auth.identity).toEqual(USER);
  });

  it("is adopted by a signed-out tab", async () => {
    server({ b: BOB });
    const ref = await mountAuth();
    store("b", "user");
    await otherTab();
    expect(ref.auth.identity).toEqual(BOB);
    expect(ref.auth.ended).toBe(null);
  });
});

describe("the kept CV edit", () => {
  const sessions = {
    "POST /user/login": (call) =>
      call.body.identifier === "bob" ? { session: "b", identity: BOB } : { session: "a2", identity: USER },
    "POST /admin/login": (call) => ({
      session: "adm",
      identity: { ...ADMIN, identifier: call.body.username },
    }),
  };

  async function endWithEdit(who = USER, kind = "user", text = "my unsaved CV") {
    const api = server({ a: who, a2: USER }, sessions);
    store("a", kind);
    render(<App />);
    await signedInScreen();
    change(screen.getByTestId("draft"), text);
    await sessionDies(api);
    await waitFor(() => expect(document.querySelector("form")).toBeTruthy());
    return api;
  }
  async function adminSignIn(name) {
    change(screen.getByLabelText("Admin username"), name);
    change(screen.getByLabelText("Password"), "pw");
    click(button("Sign in as admin"));
    await signedInScreen();
  }

  it("is announced but not readable while signed out", async () => {
    await endWithEdit();
    expect(page()).toContain(copy.SALVAGED_SIGN_IN);
    expect(page()).not.toContain("my unsaved CV");
    expect(localStorage.length).toBe(0);
    expect(unloadIsBlocked()).toBe(true);
  });

  it("comes back to the same account until dismissed", async () => {
    await endWithEdit();
    await fillSignIn("alice", "pw");
    await signedInScreen();
    expect(page()).toContain(copy.SALVAGED_HEADING);
    expect(page()).toContain("my unsaved CV");
    click(button(copy.SALVAGED_DISMISS));
    expect(page()).not.toContain("my unsaved CV");
    expect(unloadIsBlocked()).toBe(false);
  });

  it("is dropped when a different account signs in", async () => {
    await endWithEdit();
    await fillSignIn("bob", "pw");
    await signedInScreen();
    expect(page()).not.toContain("my unsaved CV");
    expect(unloadIsBlocked()).toBe(false);
  });

  it("survives a switch from the admin token to an admin name", async () => {
    await endWithEdit(ADMIN_TOKEN, "admin_token");
    await adminSignIn("root");
    expect(page()).toContain("my unsaved CV");
  });

  it("is not passed between two admin names", async () => {
    await endWithEdit(ADMIN, "admin");
    await adminSignIn("eve");
    expect(page()).not.toContain("my unsaved CV");
  });

  it("keeps a second edit beside the first", async () => {
    const api = await endWithEdit(USER, "user", "first edit");
    await fillSignIn("alice", "pw");
    await signedInScreen();
    change(screen.getByTestId("draft"), "second edit");
    await sessionDies(api);
    await screen.findByLabelText("Name");
    await fillSignIn("alice", "pw");
    await signedInScreen();
    expect(page()).toContain("first edit");
    expect(page()).toContain(copy.salvagedNumber(1, 2));
    expect(screen.getAllByRole("button", { name: "Copy" }).length).toBe(2);
    expect(button(copy.SALVAGED_DISMISS_ALL)).toBeTruthy();
  });

  it("copies the chosen text", async () => {
    const write = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { value: { writeText: write }, configurable: true });
    await endWithEdit();
    await fillSignIn("alice", "pw");
    await signedInScreen();
    await act(async () => { click(button("Copy")); });
    expect(write).toHaveBeenCalledWith("my unsaved CV");
    expect(button("copied ✓")).toBeTruthy();
    delete navigator.clipboard;
  });

  it("is named in the log-out confirm, and logging out drops it", async () => {
    await endWithEdit();
    await fillSignIn("alice", "pw");
    await signedInScreen();
    logOut();
    expect(page()).toContain(copy.UNSAVED_EDIT_LOGOUT);
    click(button("Log out anyway"));
    await screen.findByLabelText("Name");
    expect(page()).not.toContain(copy.SALVAGED_SIGN_IN);
    expect(unloadIsBlocked()).toBe(false);
  });

  it("is kept when another tab signs out", async () => {
    server({ a: USER });
    store("a", "user");
    render(<App />);
    await signedInScreen();
    change(screen.getByTestId("draft"), "my unsaved CV");
    localStorage.removeItem("agentic.token");
    await otherTab();
    await screen.findByLabelText("Name");
    expect(page()).toContain(copy.SIGNED_OUT_ELSEWHERE);
    expect(page()).toContain(copy.SALVAGED_SIGN_IN);
    expect(page()).not.toContain("my unsaved CV");
  });

  it("does not tell the person to reload after another account signed in elsewhere", async () => {
    server({ a: USER, b: BOB });
    store("a", "user");
    render(<App />);
    await signedInScreen();
    change(screen.getByTestId("draft"), "my unsaved CV");
    store("b", "user");
    await otherTab();
    await screen.findByLabelText("Name");
    expect(page()).toContain(copy.SIGNED_IN_ELSEWHERE_KEPT);
    expect(page()).not.toContain(copy.SIGNED_IN_ELSEWHERE);
  });
});

describe("views", () => {
  async function start(who = USER) {
    const api = server({ tok: who, b: BOB }, { "POST /user/login": { session: "b", identity: BOB } });
    store("tok", who.role === "admin" ? "admin" : "user");
    render(<App />);
    await signedInScreen();
    return api;
  }

  it("keeps every view mounted and shows one", async () => {
    await start();
    expect(shown("pipeline")).toBe(true);
    change(screen.getByTestId("draft"), "still here");
    nav("Knowledge Base");
    expect(shown("kb")).toBe(true);
    expect(shown("pipeline")).toBe(false);
    expect(panel("pipeline").dataset.active).toBe("false");
    expect(screen.getByTestId("draft").value).toBe("still here");
  });

  it("gives a user no admin view and asks for no counts", async () => {
    const api = await start();
    await tick();
    expect(screen.queryByRole("button", { name: /^Admin/ })).toBe(null);
    expect(screen.queryByTestId("view-admin")).toBe(null);
    expect(api.sent("GET", "/admin/summary").length).toBe(0);
  });

  it("gives an admin the console and a badge", async () => {
    await start(ADMIN);
    expect((await screen.findByTitle("3 waiting")).textContent).toBe("3");
    nav("Admin");
    expect(shown("admin")).toBe(true);
  });

  it("tells the other views an account was deleted", async () => {
    await start(ADMIN);
    click(button("stub delete account"));
    for (const id of ["pipeline", "kb", "build", "runs"]) expect(panel(id).dataset.deleted).toBe("1");
    expect(panel("build").dataset.id).toBe("u9");
  });

  it("opens a resumed run on Pipeline", async () => {
    await start();
    nav("Runs");
    click(button("stub resume"));
    expect(shown("pipeline")).toBe(true);
    expect(JSON.parse(panel("pipeline").dataset.resume)).toEqual({ id: "r7", mode: "live", mine: true });
  });

  it("starts the next account on Pipeline with nothing to resume", async () => {
    await start();
    nav("Runs");
    click(button("stub resume"));
    nav("Settings");
    logOut();
    await screen.findByLabelText("Name");
    await fillSignIn("bob", "pw");
    await signedInScreen();
    expect(shown("pipeline")).toBe(true);
    expect(panel("pipeline").dataset.resume).toBe("null");
  });

  it("contains a crash to its own panel", async () => {
    globalThis.__settingsThrows = true;
    vi.spyOn(console, "error").mockImplementation(() => {});
    await start();
    expect(page()).toContain("this panel hit an error · settings");
    expect(panel("pipeline")).toBeTruthy();
  });

  it("reports whether the backend answers", async () => {
    await start();
    await screen.findByText("backend connected");
  });
});
