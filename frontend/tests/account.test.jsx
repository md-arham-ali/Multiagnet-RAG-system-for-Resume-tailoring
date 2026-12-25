// The Account page (password, first password, export, saved CVs, runs, delete
// account) and Settings. AuthContext, CvContext and LoginScreen are real; the
// CV strip is stubbed.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { AuthProvider, useAuth, accountKey } from "../src/AuthContext.jsx";
import { CvProvider } from "../src/CvContext.jsx";
import Account from "../src/components/Account.jsx";
import LoginScreen from "../src/components/LoginScreen.jsx";
import SettingsView from "../src/components/SettingsView.jsx";
import { get } from "../src/api.js";
import { useUnsavedEdit } from "../src/unsavedEdit.js";
import { useShownSecret, clearLostNames, peekLostNames } from "../src/shownSecret.js";
import * as copy from "../src/copy.js";
import { mockApi, reply, deferred } from "./helpers.js";

vi.mock("../src/components/CvStrip.jsx", async () => {
  const React = await import("react");
  const { useCv } = await import("../src/CvContext.jsx");
  return {
    default: ({ allowDelete, onOpenRuns }) => {
      const { noteDeleted } = useCv();
      return React.createElement(
        "div",
        { "data-testid": "cv-strip", "data-delete": String(!!allowDelete) },
        React.createElement("button", { onClick: () => noteDeleted("cv1") }, "stub delete cv"),
        React.createElement("button", { onClick: onOpenRuns }, "stub open runs")
      );
    },
  };
});

const USER = { role: "user", identifier: "alice", profile_id: "p1", runs_remaining: 3 };
const ADMIN = { role: "admin", identifier: "root", profile_id: "p-__admin__" };
const SESSION = { via: "session", has_password: true, expires_at: "2026-12-30T10:00:00Z" };
const TOKEN_NO_PASSWORD = { via: "token", has_password: false };

const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const change = (element, value) => fireEvent.change(element, { target: { value } });
const click = (element) => fireEvent.click(element);
const button = (name) => screen.getByRole("button", { name });
const page = () => document.body.textContent;
const signedOut = () => waitFor(() => expect(screen.queryByTestId("cv-strip")).toBe(null));
const down = () => { throw new TypeError("x"); };
const stored = () => localStorage.getItem("agentic.token");

let saved; // download names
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
  clearLostNames();
});

async function mount({ who = USER, me = SESSION, runs = [], kind, routes = {}, active = true } = {}) {
  const api = mockApi({
    "GET /auth/me": who,
    "GET /profile/cv": { cv: null },
    "GET /runs": { runs },
    "GET /user/me": me,
    "GET /admin/me": me,
    "GET /user/policy": {},
    "POST /user/logout": {},
    "POST /admin/logout": {},
    ...routes,
  });
  localStorage.setItem("agentic.token", "tok");
  localStorage.setItem("agentic.session_kind", kind ?? (who.role === "admin" ? "admin" : "user"));
  const ref = {};
  const onNavigate = vi.fn();
  function Gate({ active }) {
    const auth = useAuth();
    ref.auth = auth;
    if (!auth.ready) return null;
    if (!auth.identity) return <LoginScreen />;
    return (
      <CvProvider key={accountKey(auth.identity)}>
        <Account active={active} onNavigate={onNavigate} />
      </CvProvider>
    );
  }
  const view = render(<AuthProvider><Gate active={active} /></AuthProvider>);
  await screen.findByTestId("cv-strip");
  await tick();
  const show = async (active) => {
    view.rerender(<AuthProvider><Gate active={active} /></AuthProvider>);
    await tick();
  };
  return { api, ref, onNavigate, show };
}

describe("the page", () => {
  it("asks for nothing while another view is open", async () => {
    const { api, show } = await mount({ active: false });
    expect(api.sent("GET", "/runs").length).toBe(0);
    expect(api.sent("GET", "/user/me").length).toBe(0);
    expect(api.sent("GET", "/auth/me").length).toBe(1);
    await show(true);
    expect(api.sent("GET", "/runs")[0].full).toBe("/runs?mine=1");
    expect(api.sent("GET", "/auth/me").length).toBe(2);
  });

  it("re-reads the runs and the identity each time it opens", async () => {
    const { api, show } = await mount();
    await show(false);
    await show(true);
    expect(api.sent("GET", "/runs").length).toBe(2);
    expect(api.sent("GET", "/auth/me").length).toBe(3);
  });

  it("shows a user no run counter and no top-up while live runs are admin only", async () => {
    await mount({ who: { ...USER, runs_remaining: 0 } });
    expect(page()).not.toContain("runs remaining");
    expect(page()).not.toContain(copy.NO_RUNS_HEADING);
  });

  it("shows an admin no limit and no account deletion", async () => {
    await mount({ who: ADMIN });
    expect(page()).toContain("unlimited");
    expect(screen.queryByRole("button", { name: copy.DELETE_ACCOUNT_BUTTON })).toBe(null);
  });

  it("lets the CV be deleted here, and reads the runs again when it was", async () => {
    const { api, onNavigate } = await mount();
    expect(screen.getByTestId("cv-strip").dataset.delete).toBe("true");
    click(button("stub delete cv"));
    await tick();
    expect(api.sent("GET", "/runs").length).toBe(2);
    click(button("stub open runs"));
    expect(onNavigate).toHaveBeenCalledWith("runs");
  });
});

describe("your runs", () => {
  const run = (i, extra = {}) => ({ id: `run-${i}`, started: "2026-12-01T09:30:00", mode: "demo", completed: true, ...extra });

  it("lists the newest ten of the caller's own", async () => {
    const runs = [run("other", { mine: false, saved: true }), ...Array.from({ length: 11 }, (_, i) => run(i))];
    await mount({ runs });
    expect(page()).toContain("run-9");
    expect(page()).not.toContain("run-10");
    expect(page()).not.toContain("run-other");
    expect(page()).not.toContain(copy.SAVED_CVS_HEADING);
  });

  it("says when there are none", async () => {
    await mount();
    expect(page()).toContain("no runs yet");
  });

  it("shows a failed load with a retry", async () => {
    const { api } = await mount({ routes: { "GET /runs": () => reply(500, { detail: "boom" }) } });
    expect(page()).toContain("could not load your runs");
    api.on("GET /runs", { runs: [run(1)] });
    click(button("try again"));
    await tick();
    expect(page()).toContain("run-1");
  });
});

describe("saved CVs", () => {
  const row = (extra = {}) => ({ id: "r1", started: "2026-12-01T09:30:00", saved: true, completed: true, ...extra });

  it("downloads under the server's name, or the run's when it sends none", async () => {
    const { api } = await mount({
      runs: [row({ export_names: { md: "alice-cv.md" }, review: { edited: true } })],
      routes: { "GET /runs/r1/document": () => reply(200, "text") },
    });
    expect(page()).toContain(copy.SAVED_CV_EDITED);
    await act(async () => { click(button(".md")); });
    await act(async () => { click(button(".txt")); });
    await waitFor(() => expect(saved).toEqual(["alice-cv.md", "cv-r1.txt"]));
    expect(api.sent("GET", "/runs/r1/document").map((c) => c.full)).toEqual([
      "/runs/r1/document?fmt=md", "/runs/r1/document?fmt=txt",
    ]);
  });

  it("shows why a download was refused", async () => {
    await mount({ runs: [row()], routes: { "GET /runs/r1/document": () => reply(404, { detail: "no saved file" }) } });
    await act(async () => { click(button(".md")); });
    await screen.findByText("no saved file");
    expect(saved).toEqual([]);
  });

  it.each([
    [undefined, copy.FINAL_DELETE_CONFIRM, copy.FINAL_DELETE_CONFIRM_ERASED],
    ["2026-12-02", copy.FINAL_DELETE_CONFIRM_ERASED, copy.FINAL_DELETE_CONFIRM],
  ])("asks first, in words for an erased run or not (%s)", async (erased, words, other) => {
    const { api } = await mount({ runs: [row({ cv_erased_at: erased })] });
    click(button("Delete"));
    await tick();
    expect(page()).toContain(words);
    expect(page()).not.toContain(other);
    expect(api.sent("DELETE", "/runs/r1/document").length).toBe(0);
    click(button("Keep"));
    expect(page()).not.toContain(words);
  });

  it.each([
    ["deleted", () => reply(204)],
    ["already gone", () => reply(404, { detail: "gone" })],
  ])("drops the row once %s", async (_, answer) => {
    const { api } = await mount({ runs: [row()], routes: { "DELETE /runs/r1/document": answer } });
    click(button("Delete"));
    await tick();
    api.on("GET /runs", { runs: [row({ saved: false })] });
    click(button(copy.FINAL_DELETE_SAVED));
    await waitFor(() => expect(page()).not.toContain(copy.SAVED_CVS_HEADING));
    expect(api.sent("DELETE", "/runs/r1/document").length).toBe(1);
  });

  it("keeps the confirm and says why when the delete fails", async () => {
    await mount({ runs: [row()], routes: { "DELETE /runs/r1/document": () => reply(500, { detail: "disk" }) } });
    click(button("Delete"));
    await tick();
    click(button(copy.FINAL_DELETE_SAVED));
    await screen.findByText(copy.finalDeleteFailed("disk"));
    expect(button(copy.FINAL_DELETE_SAVED).disabled).toBe(false);
  });
});

describe("export", () => {
  it("downloads a dated zip with the bearer", async () => {
    const { api } = await mount({ routes: { "GET /me/export": () => reply(200, "zip") } });
    await act(async () => { click(button(copy.EXPORT_BUTTON)); });
    await waitFor(() => expect(saved.length).toBe(1));
    expect(saved[0]).toMatch(/^agentic-data-\d{4}-\d{2}-\d{2}\.zip$/);
    expect(api.sent("GET", "/me/export")[0].auth).toBe("Bearer tok");
  });

  it("shows the server's sentence when it cannot be built", async () => {
    await mount({ routes: { "GET /me/export": () => reply(413, { detail: "too large for one file" }) } });
    await act(async () => { click(button(copy.EXPORT_BUTTON)); });
    await screen.findByText("too large for one file");
    expect(button(copy.EXPORT_BUTTON).disabled).toBe(false);
  });
});

describe("which password part shows", () => {
  it.each([
    [USER, "/user/me", "/admin/me"],
    [ADMIN, "/admin/me", "/user/me"],
  ])("reads only the %#th role's route", async (who, route, other) => {
    const { api } = await mount({ who });
    expect(api.sent("GET", route).length).toBe(1);
    expect(api.sent("GET", other).length).toBe(0);
  });

  it("offers a change to a password session", async () => {
    await mount();
    expect(page()).toContain(copy.PASSWORD_HEADING);
    expect(page()).toContain(copy.sessionEnds(new Date(SESSION.expires_at).toLocaleString()));
  });

  it.each([
    [ADMIN, { via: "admin_token" }, copy.PASSWORD_ADMIN_TOKEN],
    [USER, { via: "token", has_password: true }, copy.PASSWORD_USE_SESSION],
  ])("explains why there is no form (%#)", async (who, me, words) => {
    await mount({ who, me });
    expect(page()).toContain(words);
    expect(document.querySelector('input[type="password"]')).toBe(null);
  });

  it("hides when the server has no such route", async () => {
    await mount({ me: () => reply(404, { detail: "Not Found" }) });
    expect(page()).not.toContain(copy.PASSWORD_UNAVAILABLE);
    expect(page()).not.toContain(copy.PASSWORD_HEADING);
  });

  it("says when it cannot be read, and retries", async () => {
    const { api } = await mount({ me: () => reply(500, { detail: "boom" }) });
    expect(page()).toContain(copy.PASSWORD_UNAVAILABLE);
    api.on("GET /user/me", SESSION);
    click(button("retry"));
    await tick();
    expect(page()).toContain(copy.PASSWORD_HEADING);
  });
});

describe("change password", () => {
  async function fill(next = "new password 1", again = next) {
    change(screen.getByPlaceholderText("current password"), "old password");
    change(screen.getByPlaceholderText("new password"), next);
    change(screen.getByPlaceholderText("new password again"), again);
    await act(async () => { click(button("Change password")); });
  }

  it("sends nothing when the two new ones differ", async () => {
    const { api } = await mount();
    await fill("one password", "two password");
    expect(page()).toContain(copy.PASSWORDS_DIFFER);
    expect(api.sent("POST", "/user/password").length).toBe(0);
  });

  it.each([
    [USER, "/user/password"],
    [ADMIN, "/admin/password"],
  ])("signs out to the new-password screen (%#)", async (who, route) => {
    const { api } = await mount({ who, routes: { [`POST ${route}`]: { reauth_required: true } } });
    await fill();
    await signedOut();
    expect(api.sent("POST", route)[0].body).toEqual({ current: "old password", new: "new password 1" });
    expect(page()).toContain(copy.PASSWORD_CHANGED);
    expect(stored()).toBe(null);
  });

  it("keeps an unsaved CV edit for after the new sign-in", async () => {
    await mount({ routes: { "POST /user/password": { reauth_required: true } } });
    renderHook(() => useUnsavedEdit("edit in progress"));
    await fill();
    await signedOut();
    expect(page()).toContain(copy.SALVAGED_SIGN_IN);
    expect(page()).not.toContain("edit in progress");
  });

  it("clears the boxes when the server keeps the session", async () => {
    await mount({ routes: { "POST /user/password": { reauth_required: false } } });
    await fill();
    await waitFor(() => expect(screen.getByPlaceholderText("current password").value).toBe(""));
    expect(screen.getByPlaceholderText("new password").value).toBe("");
  });

  it("stays signed in after a wrong current password, having checked", async () => {
    const { api } = await mount({ routes: { "POST /user/password": () => reply(400, { detail: "wrong current password" }) } });
    const before = api.sent("GET", "/auth/me").length;
    await fill();
    await screen.findByText("wrong current password");
    expect(api.sent("GET", "/auth/me").length).toBe(before + 1);
  });

  it("signs out with the server's sentence when too many tries ended the session", async () => {
    const { api } = await mount({ routes: { "POST /user/password": () => reply(400, { detail: "too many, signed out" }) } });
    api.on("GET /auth/me", () => reply(401, { detail: "no" }));
    await fill();
    await signedOut();
    expect(page()).toContain("too many, signed out");
  });

  it("says how long to wait on 429 without signing out", async () => {
    await mount({ routes: { "POST /user/password": () => reply(429, { detail: "x", retry_after: 45 }) } });
    await fill();
    await screen.findByText(copy.tooManyAttempts(45));
    expect(screen.getByTestId("cv-strip")).toBeTruthy();
  });

  it("warns once about a new token still on screen, then goes ahead", async () => {
    const { api } = await mount({ who: ADMIN, routes: { "POST /admin/password": { reauth_required: true } } });
    renderHook(() => useShownSecret(["carol"]));
    await fill();
    expect(page()).toContain(copy.SECRET_BEFORE_PASSWORD);
    expect(api.sent("POST", "/admin/password").length).toBe(0);
    await act(async () => { click(button("Change password")); });
    await signedOut();
    expect(api.sent("POST", "/admin/password").length).toBe(1);
    expect(peekLostNames()).toEqual(["carol"]);
  });
});

describe("set a first password", () => {
  const open = (routes = {}) => mount({ me: TOKEN_NO_PASSWORD, kind: "", routes });
  async function fill(next = "a long password", again = next) {
    change(screen.getByPlaceholderText("new password"), next);
    change(screen.getByPlaceholderText("new password again"), again);
    await act(async () => { click(button("Set password")); });
  }

  it.each([
    ["short", "short", copy.passwordTooShort(10)],
    ["x".repeat(129), "x".repeat(129), copy.passwordTooLong(128)],
    ["a long password", "another password", copy.PASSWORDS_DIFFER],
  ])("checks before sending (%#)", async (next, again, words) => {
    const { api } = await open();
    await fill(next, again);
    expect(page()).toContain(words);
    expect(api.sent("POST", "/user/password").length).toBe(0);
  });

  it("sends only the new one, stays signed in and reads the account again", async () => {
    const { api } = await open({ "POST /user/password": {} });
    api.on("GET /user/me", { via: "token", has_password: true });
    await fill();
    await screen.findByText(copy.passwordWasSet("alice"));
    await screen.findByText(copy.PASSWORD_USE_SESSION);
    expect(api.sent("POST", "/user/password")[0].body).toEqual({ new: "a long password" });
    expect(stored()).toBe("tok");
  });

  it.each([
    [() => reply(409, { detail: "a password is already set" }), "a password is already set"],
    [down, copy.SET_PASSWORD_NO_REPLY],
  ])("reads the account again when the outcome is in doubt (%#)", async (answer, words) => {
    const { api } = await open({ "POST /user/password": answer });
    const before = api.sent("GET", "/user/me").length;
    await fill();
    await screen.findByText(words);
    expect(api.sent("GET", "/user/me").length).toBe(before + 1);
  });

  it.each([
    [() => reply(429, { detail: "x", retry_after: 10 }), copy.tooManyAttempts(10)],
    [() => reply(400, { detail: "too common" }), "too common"],
  ])("keeps the form after a clear refusal (%#)", async (answer, words) => {
    await open({ "POST /user/password": answer });
    await fill();
    await screen.findByText(words);
    expect(button("Set password").disabled).toBe(false);
  });
});

describe("delete account", () => {
  async function openDelete(options = {}) {
    const m = await mount(options);
    await act(async () => { click(button(copy.DELETE_ACCOUNT_BUTTON)); });
    return m;
  }
  const box = (label = copy.DELETE_ACCOUNT_PASSWORD) => screen.getByLabelText(label);
  async function confirm(value = "my password", label) {
    change(box(label), value);
    await act(async () => { click(button(copy.DELETE_ACCOUNT_YES)); });
  }
  const refuse = (status, extra = {}) => () => reply(status, { detail: `refused ${status}`, ...extra });

  it("only opens on the first click, and sends nothing", async () => {
    const { api, show } = await openDelete();
    expect(page()).toContain(copy.DELETE_ACCOUNT_WARNING);
    expect(page()).not.toContain(copy.DELETE_ACCOUNT_LOSES_EDIT);
    expect(button(copy.DELETE_ACCOUNT_YES).disabled).toBe(true);
    expect(api.sent("POST", "/me/delete").length).toBe(0);
    change(box(), "typed");
    await show(false);
    await show(true);
    expect(screen.queryByLabelText(copy.DELETE_ACCOUNT_PASSWORD)).toBe(null);
  });

  it("closes on Keep my account", async () => {
    await openDelete();
    click(button("Keep my account"));
    expect(page()).not.toContain(copy.DELETE_ACCOUNT_WARNING);
  });

  it("warns that an unsaved edit goes too, and keeps none", async () => {
    renderHook(() => useUnsavedEdit("doomed edit"));
    await openDelete({ routes: { "POST /me/delete": {} } });
    expect(page()).toContain(copy.DELETE_ACCOUNT_LOSES_EDIT);
    await confirm();
    await signedOut();
    expect(page()).not.toContain(copy.SALVAGED_SIGN_IN);
  });

  it("sends the password as typed and signs out", async () => {
    const { api } = await openDelete({ routes: { "POST /me/delete": {} } });
    await confirm(" pass word ");
    await signedOut();
    expect(api.sent("POST", "/me/delete")[0].body).toEqual({ password: " pass word " });
    expect(page()).toContain(copy.ACCOUNT_DELETED);
    expect(stored()).toBe(null);
  });

  it("asks a token sign-in for the token, trimmed", async () => {
    const { api } = await openDelete({ me: TOKEN_NO_PASSWORD, kind: "", routes: { "POST /me/delete": {} } });
    expect(box(copy.DELETE_ACCOUNT_TOKEN).getAttribute("autocomplete")).toBe("off");
    await confirm("  tok  ", copy.DELETE_ACCOUNT_TOKEN);
    await signedOut();
    expect(api.sent("POST", "/me/delete")[0].body).toEqual({ token: "tok" });
  });

  it.each([
    [400, "refused 400"],
    [503, "refused 503"],
    [429, copy.tooManyAttempts(20)],
  ])("stays signed in after a %s", async (status, words) => {
    await openDelete({ routes: { "POST /me/delete": refuse(status, { retry_after: 20 }) } });
    await confirm();
    await screen.findByText(words);
    expect(stored()).toBe("tok");
    expect(page()).not.toContain(copy.DELETE_ACCOUNT_NO_REPLY);
  });

  it("signs out as an ended session on 401", async () => {
    await openDelete({ routes: { "POST /me/delete": refuse(401) } });
    await confirm();
    await signedOut();
    expect(page()).toContain("refused 401");
    expect(page()).not.toContain(copy.ACCOUNT_DELETED);
  });

  it("signs out when the wrong password that answered 400 ended the session", async () => {
    const { api } = await openDelete({ routes: { "POST /me/delete": refuse(400) } });
    api.on("GET /auth/me", () => reply(401, { detail: "no" }));
    await confirm();
    await signedOut();
    expect(page()).toContain("refused 400");
  });

  it.each([
    ["no answer", down],
    ["a 500", () => reply(500, { detail: "boom" })],
  ])("counts a dead credential after %s as deleted", async (_, answer) => {
    const { api } = await openDelete({ routes: { "POST /me/delete": answer } });
    api.on("GET /auth/me", () => reply(401, { detail: "no" }));
    await confirm();
    await signedOut();
    expect(page()).toContain(copy.ACCOUNT_DELETED);
    expect(stored()).toBe(null);
  });

  it("claims neither way when the account still answers", async () => {
    await openDelete({ routes: { "POST /me/delete": down } });
    await confirm();
    await screen.findByText(copy.DELETE_ACCOUNT_NO_REPLY);
    expect(stored()).toBe("tok");
  });

  async function unanswered() {
    const m = await openDelete({ routes: { "POST /me/delete": down } });
    m.api.on("GET /auth/me", down);
    await confirm();
    await screen.findByText(copy.DELETE_ACCOUNT_NO_REPLY);
    m.api.on("GET /runs", () => reply(401, { detail: "no" }));
    return m;
  }
  const otherRequest = () => act(async () => { await get("/runs").catch(() => {}); });

  it("says it could not confirm when the session dies soon after", async () => {
    renderHook(() => useUnsavedEdit("edit"));
    await unanswered();
    await otherRequest();
    await signedOut();
    expect(page()).toContain(copy.ACCOUNT_NOT_CONFIRMED);
    expect(page()).not.toContain(copy.SALVAGED_SIGN_IN);
  });

  it("reads it as an ended session after five minutes", async () => {
    await unanswered();
    const later = Date.now() + 5 * 60 * 1000 + 1;
    vi.spyOn(Date, "now").mockReturnValue(later);
    await otherRequest();
    await signedOut();
    expect(page()).toContain(copy.SESSION_ENDED.user);
    expect(page()).not.toContain(copy.ACCOUNT_NOT_CONFIRMED);
  });

  async function inFlight(options = {}) {
    const answer = deferred();
    const m = await openDelete({ ...options, routes: { "POST /me/delete": () => answer.promise } });
    await confirm("tok", options.label);
    return { ...m, answer };
  }
  const settle = (answer, value) => act(async () => { answer.resolve(value); });

  it("is not read as an ended session while the delete is running", async () => {
    const { api, answer } = await inFlight();
    expect(button(copy.DELETE_ACCOUNT_BUSY).disabled).toBe(true);
    api.on("GET /runs", () => reply(401, { detail: "no" }));
    await otherRequest();
    expect(screen.getByTestId("cv-strip")).toBeTruthy();
    await settle(answer, {});
    await signedOut();
    expect(page()).toContain(copy.ACCOUNT_DELETED);
  });

  const otherTab = async () => {
    act(() => { window.dispatchEvent(new StorageEvent("storage", { key: "agentic.token" })); });
    await tick();
  };

  it("holds back another tab's sign-out until the delete has answered", async () => {
    const { answer } = await inFlight();
    localStorage.removeItem("agentic.token");
    await otherTab();
    expect(screen.getByTestId("cv-strip")).toBeTruthy();
    await settle(answer, reply(400, { detail: "wrong" }));
    await signedOut();
    expect(page()).toContain(copy.SIGNED_OUT_ELSEWHERE);
  });

  it("does not blame an unanswered delete for another account signing in", async () => {
    const { api } = await unanswered();
    api.on("GET /auth/me", (call) => {
      if (call.auth === "Bearer b") return { ...USER, identifier: "bob", profile_id: "p2" };
      throw new TypeError("x");
    });
    localStorage.setItem("agentic.token", "b");
    await otherTab();
    await signedOut();
    expect(page()).toContain(copy.SIGNED_IN_ELSEWHERE);
    expect(page()).not.toContain(copy.ACCOUNT_NOT_CONFIRMED);
  });

  it("still reports the deletion after a log out", async () => {
    const { ref, answer } = await inFlight();
    act(() => ref.auth.logout());
    await settle(answer, {});
    await screen.findByText(copy.ACCOUNT_DELETED);
    expect(stored()).toBe(null);
  });

  it("does not claim success after a log out when the server was not done", async () => {
    const { api, ref, answer } = await inFlight({ me: TOKEN_NO_PASSWORD, kind: "", label: copy.DELETE_ACCOUNT_TOKEN });
    act(() => ref.auth.logout());
    await settle(answer, reply(503, { detail: "closing" }));
    await screen.findByText(copy.ACCOUNT_NOT_CONFIRMED);
    expect(screen.getByLabelText("Access token")).toBeTruthy();
    await waitFor(() => expect(api.sent("POST", "/user/logout").length).toBe(2));
    expect(api.sent("POST", "/user/logout").map((c) => c.auth)).toEqual(["Bearer tok", "Bearer tok"]);
  });

  it("leaves a log out as it is when the delete was clearly refused", async () => {
    const { ref, answer } = await inFlight();
    act(() => ref.auth.logout());
    await settle(answer, reply(400, { detail: "wrong" }));
    await tick();
    expect(page()).not.toContain(copy.ACCOUNT_NOT_CONFIRMED);
    expect(page()).not.toContain(copy.ACCOUNT_DELETED);
  });
});

describe("settings", () => {
  const config = {
    test_mode: "dev",
    models: { matching: "model-a", supervisor: "model-b", brand_new: "model-c" },
    keys_present: { openai: true, anthropic: false },
  };

  it("loads only when opened, then names each agent and provider", async () => {
    const api = mockApi({ "GET /config": config });
    const view = render(<SettingsView active={false} />);
    expect(api.calls.length).toBe(0);
    view.rerender(<SettingsView active />);
    await screen.findByText("Matching");
    expect(screen.getByText(copy.MODEL_ROLE_TITLES.supervisor)).toBeTruthy();
    expect(screen.getByText("brand_new")).toBeTruthy();
    expect(screen.getByText("openai").nextSibling.textContent).toBe("connected");
    expect(screen.getByText("anthropic").nextSibling.textContent).toBe("not set");
  });

  it("shows a failure with a retry", async () => {
    const api = mockApi({ "GET /config": down });
    render(<SettingsView active />);
    await screen.findByText("could not load settings");
    api.on("GET /config", config);
    click(button("try again"));
    await screen.findByText("Matching");
  });
});

// Literal phrases: the tests above compare the constants with themselves.
describe("what the wording says about agent memory", () => {
  it("says account deletion and the export cover it", () => {
    expect(copy.DELETE_ACCOUNT_WARNING).toMatch(/This deletes[^.]*agent memory/);
    expect(copy.DELETE_ACCOUNT_WARNING).not.toMatch(/not removed/i);
    expect(copy.adminDeleteConfirm("ali")).toMatch(/everything in it:[^?]*agent memory/);
    expect(copy.EXPORT_HELP).toMatch(/as one \.zip:[^.]*agent memory/);
    expect(copy.EXPORT_HELP).toContain("everything this account owns");
  });

  it("says deleting one CV keeps those lines", () => {
    expect(copy.CV_DELETE_KEEPS_TAILORED).toContain("lines kept in agent memory until you delete your account");
  });

  it("names the account's own memory at the final review", () => {
    expect(copy.FEEDBACK_LABEL_KEPT).toContain("your account's agent memory");
    expect(copy.FINAL_EDIT_HELP).toContain("your account's agent memory");
  });
});
