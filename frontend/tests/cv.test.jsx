// CvContext, CvStrip (upload, confirm, cancel, delete, sign-out), CvPreview and
// StoredCvs (the other CVs the server still holds).
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { mockApi, reply } from "./helpers.js";
import { AuthProvider, useAuth, accountKey } from "../src/AuthContext.jsx";
import { CvProvider, useCv } from "../src/CvContext.jsx";
import CvStrip from "../src/components/CvStrip.jsx";
import CvPreview from "../src/components/CvPreview.jsx";
import StoredCvs from "../src/components/StoredCvs.jsx";
import * as C from "../src/copy.js";

const USER = { identifier: "ali", role: "user", profile_id: "p1", runs_remaining: 3 };
const ADMIN = { identifier: "root", role: "admin", profile_id: "admin" };
const CV = { id: "cv1", filename: "old.pdf", pages: 1, uploaded_at: "2026-12-01T00:00:00Z" };
const NEW = { id: "new1", filename: "new.pdf" };
const uploaded = (extra = {}) => ({ cv: NEW, stored: "pending", preview: { sections: [] }, ...extra });
// backend/routes/cv.py CV_REPLACED (DEC-424) and CV_IN_USE_AGAIN (DEC-423).
const REPLACED = "A newer upload replaced this one, so it can't be used. Upload this file again to use it.";
const IN_USE_AGAIN =
  "This CV is no longer one of your older CVs: it was uploaded again since. It was not deleted.";

const text = () => document.body.textContent;
const shows = (s) => waitFor(() => expect(text()).toContain(s));
const button = (name) => screen.getByRole("button", { name });
const noButton = (name) => expect(screen.queryByRole("button", { name })).toBeNull();
const click = (name) => fireEvent.click(button(name));

let xhrs;
class FakeXHR {
  constructor() {
    this.headers = {};
    this.upload = {};
    xhrs.push(this);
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
  respond(status, body) {
    this.status = status;
    this.responseText = typeof body === "string" ? body : JSON.stringify(body);
    this.onload();
  }
}
beforeEach(() => {
  xhrs = [];
  vi.stubGlobal("XMLHttpRequest", FakeXHR);
});

let auth;
let cvApi;
function CvProbe() {
  cvApi = useCv();
  return null;
}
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

// `cv` is what the server holds as current; the test may change h.server.cv.
async function mount({ me = USER, cv = CV, routes = {}, props = {} } = {}) {
  localStorage.setItem("agentic.token", "tok");
  const server = { cv };
  const api = mockApi({
    "GET /auth/me": me,
    "GET /profile/cv": () => ({ cv: server.cv }),
    "DELETE /profile/cv/new1": reply(204),
    "POST /user/logout": {},
    ...routes,
  });
  const tree = (strip) => (
    <AuthProvider>
      <Signed>{strip && <CvStrip {...props} />}</Signed>
    </AuthProvider>
  );
  const view = render(tree(true));
  await waitFor(() => expect(text()).toContain("CV·"));
  await waitFor(() => expect(text()).not.toContain("checking…"));
  return {
    api,
    server,
    removeStrip: () => view.rerender(tree(false)),
    deletes: () => api.calls.filter((c) => c.method === "DELETE"),
    reads: () => api.sent("GET", "/profile/cv").length,
  };
}

// jsdom's Blob may lack text(): the magic bytes come from a stubbed slice.
function pdf({ head = "%PDF-", size } = {}) {
  const file = new File(["%PDF-1.4"], "new.pdf", { type: "application/pdf" });
  file.slice = () => ({ text: async () => head });
  if (size !== undefined) Object.defineProperty(file, "size", { value: size });
  return file;
}
const input = () => document.querySelector('input[type="file"]');
const pick = (file) => act(async () => fireEvent.change(input(), { target: { files: [file] } }));

async function send(file = pdf()) {
  const n = xhrs.length;
  await pick(file);
  await waitFor(() => expect(xhrs).toHaveLength(n + 1));
  return xhrs.at(-1);
}
async function toPreview(body = uploaded()) {
  const xhr = await send();
  await act(async () => xhr.respond(200, body));
  await shows(C.CV_PREVIEW_HEADING);
}
const flush = () => act(() => new Promise((done) => setTimeout(done, 0)));

describe("which CV the strip shows", () => {
  it("shows the current CV's name, pages and date", async () => {
    await mount();
    expect(text()).toContain("old.pdf · 1 page · uploaded ");
    expect(button("Replace")).toBeTruthy();
    noButton("Delete");
  });

  it.each([
    ["a user", USER, C.CV_NONE],
    ["the admin", ADMIN, C.CV_SAMPLE],
  ])("tells %s with no CV what runs use", async (_n, me, shown) => {
    await mount({ me, cv: null });
    expect(text()).toContain(shown);
    expect(button("Upload PDF")).toBeTruthy();
  });

  it.each([404, 405])("offers no upload when the server has no CV routes (%s)", async (status) => {
    await mount({ routes: { "GET /profile/cv": reply(status, { detail: "Not Found" }) } });
    expect(text()).toContain(C.CV_UNAVAILABLE);
    noButton("Upload PDF");
    await pick(pdf());
    await flush();
    expect(xhrs).toHaveLength(0);
  });

  it("says a failed check, and retries", async () => {
    let broken = true;
    await mount({
      routes: { "GET /profile/cv": () => (broken ? reply(500, { detail: "db" }) : { cv: CV }) },
    });
    expect(text()).toContain(`${C.CV_CHECK_FAILED} — 500 db`);
    broken = false;
    click("retry");
    await shows("old.pdf");
  });
});

describe("uploading", () => {
  it.each([
    ["over 5 MB", { size: 5 * 1024 * 1024 + 1 }, C.CV_ERRORS.tooLarge],
    ["not a PDF by its bytes", { head: "PK\u0003\u0004x" }, C.CV_ERRORS.notPdf],
  ])("sends nothing for a file %s", async (_n, file, shown) => {
    await mount();
    await pick(pdf(file));
    await shows(shown);
    expect(xhrs).toHaveLength(0);
  });

  it("sends the file with the credential and shows progress, reading, then the preview", async () => {
    await mount();
    const file = pdf();
    const xhr = await send(file);
    expect([xhr.method, xhr.url]).toEqual(["POST", "/api/profile/cv"]);
    expect(xhr.headers.authorization).toBe("Bearer tok");
    expect(xhr.form.get("file").name).toBe("new.pdf");
    act(() => xhr.upload.onprogress({ lengthComputable: true, loaded: 1, total: 2 }));
    expect(text()).toContain("uploading… 50%");
    noButton("Replace");
    act(() => xhr.upload.onprogress({ lengthComputable: true, loaded: 2, total: 2 }));
    expect(text()).toContain(C.CV_READING);
    await act(async () => xhr.respond(200, uploaded()));
    expect(text()).toContain(C.CV_PREVIEW_HEADING);
    expect(text()).toContain("new.pdf");
    // Nothing is current until "Use this CV".
    expect(text()).toContain("old.pdf");
  });

  it("accepts a dropped file", async () => {
    await mount();
    const strip = input().parentElement;
    await act(async () => fireEvent.drop(strip, { dataTransfer: { files: [pdf()] } }));
    await waitFor(() => expect(xhrs).toHaveLength(1));
  });

  it.each([
    [413, "too big", C.CV_ERRORS.tooLarge],
    [415, "type", C.CV_ERRORS.notPdf],
    [422, "no_text", C.CV_ERRORS.no_text],
    [422, "no_sections", C.CV_ERRORS.no_sections],
    [422, "too_many_pages", C.CV_ERRORS.too_many_pages],
    [503, "busy", "503 busy"],
  ])("words a %s %s and keeps the old CV", async (status, detail, shown) => {
    await mount();
    const xhr = await send();
    await act(async () => xhr.respond(status, { detail }));
    expect(text()).toContain(shown);
    expect(text()).toContain("old.pdf");
    expect(button("Replace")).toBeTruthy();
  });

  it("says nothing was uploaded when the server is unreachable", async () => {
    await mount();
    const xhr = await send();
    await act(async () => xhr.onerror());
    expect(text()).toContain(C.CV_ERRORS.unreachable);
  });

  it("does not take a reply with no CV as an upload", async () => {
    await mount();
    const xhr = await send();
    await act(async () => xhr.respond(200, {}));
    expect(text()).toContain("the server did not return the uploaded CV");
    expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
  });

  it("signs out on a 401", async () => {
    await mount();
    const xhr = await send();
    await act(async () => xhr.respond(401, { detail: "expired" }));
    await shows("signed out");
  });
});

describe("confirming", () => {
  it("makes the upload current", async () => {
    const h = await mount({ routes: { "POST /profile/cv/new1/confirm": { cv: NEW } } });
    await toPreview();
    await act(async () => click("Use this CV"));
    expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
    expect(text()).toContain("new.pdf");
    expect(text()).not.toContain("old.pdf");
    expect(h.deletes()).toHaveLength(0);
  });

  it("drops a preview the server no longer has, and re-reads the CV", async () => {
    const h = await mount({ routes: { "POST /profile/cv/new1/confirm": reply(403, { detail: "gone" }) } });
    await toPreview();
    const before = h.reads();
    await act(async () => click("Use this CV"));
    expect(text()).toContain(C.CV_UPLOAD_GONE);
    expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
    await waitFor(() => expect(h.reads()).toBe(before + 1));
  });

  it("drops a preview a newer upload replaced (409), with the server's sentence", async () => {
    const h = await mount({ routes: { "POST /profile/cv/new1/confirm": reply(409, { detail: REPLACED }) } });
    await toPreview();
    const before = h.reads();
    await act(async () => click("Use this CV"));
    expect(text()).toContain(REPLACED);
    expect(text()).not.toContain(`409 ${REPLACED}`);
    expect(text()).not.toContain(C.CV_UPLOAD_GONE);
    expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
    expect(text()).toContain("old.pdf");
    await waitFor(() => expect(h.reads()).toBe(before + 1));
    // The dropped preview is no longer this strip's to delete.
    h.removeStrip();
    await flush();
    expect(h.deletes()).toHaveLength(0);
  });

  it("keeps the preview after another failure", async () => {
    await mount({ routes: { "POST /profile/cv/new1/confirm": reply(500, { detail: "disk" }) } });
    await toPreview();
    await act(async () => click("Use this CV"));
    expect(text()).toContain("500 disk");
    expect(button("Use this CV").disabled).toBe(false);
  });

  it("says the CV may have been saved when the reply is lost", async () => {
    const lost = () => {
      throw new TypeError("reset");
    };
    await mount({ routes: { "POST /profile/cv/new1/confirm": lost } });
    await toPreview();
    await act(async () => click("Use this CV"));
    expect(text()).toContain(C.CV_CONFIRM_NO_REPLY);
    expect(text()).not.toContain(C.CV_ERRORS.unreachable);
    expect(button("Use this CV").disabled).toBe(false);
  });
});

describe("cancelling and abandoning an upload", () => {
  const cancel = async () => {
    await act(async () => click("Cancel"));
    await flush();
  };

  it("deletes a pending upload only while it is pending, then re-reads", async () => {
    const h = await mount();
    await toPreview();
    const before = h.reads();
    await cancel();
    expect(h.deletes().map((c) => c.full)).toEqual(["/profile/cv/new1?pending_only=1"]);
    // Once to ask what is current before deleting, once afterwards.
    await waitFor(() => expect(h.reads()).toBe(before + 2));
    expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
  });

  it.each([
    ["current", C.CV_STORED_CURRENT],
    ["kept", C.CV_STORED_KEPT],
  ])("never deletes an upload the server calls %s", async (stored, note) => {
    const h = await mount();
    await toPreview(uploaded({ stored }));
    expect(text()).toContain(note);
    await cancel();
    expect(h.deletes()).toHaveLength(0);
  });

  it("never deletes the current CV uploaded again", async () => {
    const h = await mount();
    await toPreview({ cv: CV, preview: {} });
    await cancel();
    expect(h.deletes()).toHaveLength(0);
  });

  it("deletes a new upload from a server that sends no 'stored'", async () => {
    const h = await mount();
    await toPreview({ cv: NEW, preview: {} });
    await cancel();
    expect(h.deletes()).toHaveLength(1);
  });

  it("does not delete an upload that was confirmed elsewhere", async () => {
    const h = await mount();
    await toPreview();
    h.server.cv = NEW;
    await cancel();
    expect(h.deletes()).toHaveLength(0);
    await shows("new.pdf");
  });

  it("does not delete when it can't ask what is current", async () => {
    const h = await mount();
    await toPreview();
    h.api.on("GET /profile/cv", reply(500, { detail: "x" }));
    await cancel();
    expect(h.deletes()).toHaveLength(0);
  });

  it("deletes the first upload when a second file is chosen", async () => {
    const h = await mount();
    await toPreview();
    await send();
    expect(h.deletes().map((c) => c.full)).toEqual(["/profile/cv/new1?pending_only=1"]);
  });

  it("deletes a previewed upload when the strip is removed", async () => {
    const h = await mount();
    await toPreview();
    h.removeStrip();
    await waitFor(() => expect(h.deletes()).toHaveLength(1));
  });

  it.each([
    ["pending", 1],
    ["current", 0],
  ])("handles a %s upload that lands after the strip is gone", async (stored, count) => {
    const h = await mount();
    const xhr = await send();
    h.removeStrip();
    await act(async () => xhr.respond(200, uploaded({ stored })));
    await flush();
    expect(h.deletes()).toHaveLength(count);
  });

  const order = (h) => h.api.calls.filter((c) => c.method === "DELETE" || c.path === "/user/logout");

  it("deletes with the leaving credential before telling the server of a log out", async () => {
    const h = await mount();
    await toPreview();
    await act(async () => auth.logout());
    await waitFor(() => expect(h.api.sent("POST", "/user/logout")).toHaveLength(1));
    expect(order(h).map((c) => [c.method, c.auth])).toEqual([
      ["DELETE", "Bearer tok"],
      ["POST", "Bearer tok"],
    ]);
  });

  it("waits at log out for an upload still on its way, then deletes it once", async () => {
    const h = await mount();
    const xhr = await send();
    await act(async () => auth.logout());
    await flush();
    expect(order(h)).toHaveLength(0);
    await act(async () => xhr.respond(200, uploaded()));
    await waitFor(() => expect(h.api.sent("POST", "/user/logout")).toHaveLength(1));
    expect(order(h).map((c) => c.method)).toEqual(["DELETE", "POST"]);
    expect(h.deletes()[0].auth).toBe("Bearer tok");
  });
});

describe("deleting the current CV", () => {
  const withDelete = (answer, extra = {}) =>
    mount({ props: { allowDelete: true, ...extra }, routes: { "DELETE /profile/cv/cv1": answer } });
  const confirmDelete = async () => {
    click("Delete");
    await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Delete" }).at(-1)));
    await flush();
  };

  it("asks first, saying what is lost, and Keep sends nothing", async () => {
    const h = await withDelete(reply(204));
    click("Delete");
    expect(text()).toContain(C.CV_DELETE_CONFIRM);
    expect(text()).toContain(C.CV_DELETE_KEEPS_TAILORED);
    click("Keep");
    expect(text()).not.toContain(C.CV_DELETE_CONFIRM);
    expect(h.deletes()).toHaveLength(0);
  });

  it.each([
    ["204", reply(204)],
    ["403 (already deleted)", reply(403, { detail: "not yours" })],
  ])("announces the delete and re-reads the CV: %s", async (_n, answer) => {
    const h = await withDelete(answer);
    h.server.cv = null;
    const before = h.reads();
    await confirmDelete();
    expect(cvApi.deletedCv).toEqual({ id: "cv1" });
    expect(text()).toContain(C.CV_NONE);
    expect(text()).not.toContain(C.CV_DELETE_CONFIRM);
    expect(h.reads()).toBe(before + 1);
  });

  it("shows a newer CV that is current after deleting a stale one", async () => {
    const h = await withDelete(reply(204));
    h.server.cv = NEW;
    await confirmDelete();
    await shows("new.pdf");
  });

  it("links to Runs when an unfinished run uses the CV", async () => {
    const onOpenRuns = vi.fn();
    await withDelete(reply(409, { detail: "A run is still using it." }), { onOpenRuns });
    await confirmDelete();
    expect(text()).toContain("A run is still using it.");
    expect(cvApi.deletedCv).toBeNull();
    click(C.CV_DELETE_OPEN_RUNS);
    expect(onOpenRuns).toHaveBeenCalled();
  });

  it("shows a 503's sentence with no Runs link", async () => {
    await withDelete(reply(503, { detail: "Try later." }), { onOpenRuns: vi.fn() });
    await confirmDelete();
    expect(text()).toContain("Try later.");
    noButton(C.CV_DELETE_OPEN_RUNS);
    expect(text()).toContain("old.pdf");
  });

  const lost = () => {
    throw new TypeError("reset");
  };

  it("looks when the reply is lost, and finds it deleted", async () => {
    const h = await withDelete(lost);
    h.server.cv = null;
    await confirmDelete();
    expect(cvApi.deletedCv).toEqual({ id: "cv1" });
    expect(text()).toContain(C.CV_NONE);
  });

  it("looks when the reply is lost, and keeps a CV still there", async () => {
    await withDelete(lost);
    await confirmDelete();
    expect(cvApi.deletedCv).toBeNull();
    expect(text()).toContain("old.pdf");
    expect(text()).toContain(C.CV_DELETE_NO_REPLY);
    expect(text()).not.toContain(C.CV_ERRORS.unreachable);
  });

  it("closes a preview of the deleted CV", async () => {
    await mount();
    await toPreview(uploaded({ stored: "kept" }));
    await act(async () => cvApi.noteDeleted("new1"));
    expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
  });

  it("keeps a preview when some other CV is deleted", async () => {
    await mount();
    await toPreview();
    await act(async () => cvApi.noteDeleted("zzz"));
    expect(text()).toContain(C.CV_PREVIEW_HEADING);
  });

  it.each([
    ["closes", "new1", false, 0],
    ["keeps", "zzz", true, 1],
  ])("%s a preview when upload %s is settled elsewhere", async (_n, id, open, count) => {
    const h = await mount();
    await toPreview();
    await act(async () => cvApi.noteSettled(id));
    expect(text().includes(C.CV_PREVIEW_HEADING)).toBe(open);
    // A settled upload is no longer this strip's to delete.
    h.removeStrip();
    await flush();
    expect(h.deletes()).toHaveLength(count);
  });
});

describe("CvPreview", () => {
  const preview = {
    warnings: ["Two columns were merged."],
    sections: [{ title: "Experience", entries: [{ header: "Acme", lines: ["did a", "did b"] }] }],
  };

  it("shows what was read, with counts and warnings", () => {
    render(<CvPreview filename="cv.pdf" preview={preview} />);
    for (const s of ["cv.pdf", "Two columns were merged.", "Experience", "1 entry · 2 lines", "Acme", "did b"])
      expect(text()).toContain(s);
  });

  it("says when no section was read", () => {
    render(<CvPreview filename="cv.pdf" />);
    expect(text()).toContain("no sections were read");
  });

  it("locks both buttons while saving", () => {
    render(<CvPreview filename="cv.pdf" preview={preview} busy />);
    expect(button("saving…").disabled).toBe(true);
    expect(button("Cancel").disabled).toBe(true);
  });
});

describe("StoredCvs", () => {
  const OLD = { id: "old1", filename: "older.pdf", pages: 2, uploaded_at: "2026-11-01T00:00:00Z" };

  // A server that keeps what the test sets; confirm and delete change it, unless
  // the test gives its own route.
  async function mountStored({ cv = CV, pending = null, older = [], routes = {}, active = true, strip = false } = {}) {
    localStorage.setItem("agentic.token", "tok");
    cvApi = undefined;
    const server = { cv, pending, older };
    const onOpenRuns = vi.fn();
    const api = mockApi({
      "GET /auth/me": USER,
      "GET /profile/cv": () => ({ cv: server.cv }),
      "GET /profile/cv?with_pending=1": () => ({ cv: server.cv, pending: server.pending }),
      "GET /profile/cv/older": () => ({ cvs: server.older }),
      "POST /profile/cv/new1/confirm": () => {
        server.older = server.cv ? [server.cv, ...server.older] : server.older;
        server.cv = NEW;
        server.pending = null;
        return { cv: NEW };
      },
      "DELETE /profile/cv/new1": () => {
        server.pending = null;
        return reply(204);
      },
      "DELETE /profile/cv/old1": () => {
        server.older = server.older.filter((c) => c.id !== "old1");
        return reply(204);
      },
      ...routes,
    });
    const tree = (withStrip) => (
      <AuthProvider>
        <Signed>
          {withStrip && <CvStrip />}
          <StoredCvs active={active} onOpenRuns={onOpenRuns} />
        </Signed>
      </AuthProvider>
    );
    const view = render(tree(strip));
    await waitFor(() => expect(["ready", "unavailable"]).toContain(cvApi?.status));
    await flush();
    return {
      api,
      server,
      onOpenRuns,
      removeStrip: () => view.rerender(tree(false)),
      deletes: () => api.calls.filter((c) => c.method === "DELETE"),
      olderReads: () => api.sent("GET", "/profile/cv/older").length,
    };
  }

  const row = (name) => screen.getByText(name).closest(".px-3");
  const press = async (name) => {
    await act(async () => click(name));
    await flush();
  };
  const deleteOnly = async () => {
    click("Delete");
    await press("Delete");
  };
  const lost = () => {
    throw new TypeError("reset");
  };

  describe("the list", () => {
    it("shows the unconfirmed upload and the replaced CVs", async () => {
      await mountStored({ pending: NEW, older: [OLD] });
      expect(text()).toContain(C.OTHER_CVS_HEADING);
      expect(text()).toContain(C.OTHER_CVS_HELP);
      const pendingRow = within(row(/new\.pdf/));
      expect(pendingRow.getByText(C.PENDING_CV_TAG)).toBeTruthy();
      expect(pendingRow.getByRole("button", { name: C.PENDING_CV_USE })).toBeTruthy();
      const olderRow = within(row(/older\.pdf/));
      expect(row(/older\.pdf/).textContent).toContain("older.pdf · 2 pages · uploaded 2026-11-01");
      expect(olderRow.queryByText(C.PENDING_CV_TAG)).toBeNull();
      expect(olderRow.queryByRole("button", { name: C.PENDING_CV_USE })).toBeNull();
      expect(olderRow.getByRole("button", { name: "Delete" })).toBeTruthy();
    });

    it("lists a first upload when there is no current CV", async () => {
      await mountStored({ cv: null, pending: NEW });
      expect(text()).toContain("new.pdf");
      expect(button(C.PENDING_CV_USE)).toBeTruthy();
    });

    it("shows nothing when there is no other CV", async () => {
      const h = await mountStored();
      expect(h.olderReads()).toBeGreaterThan(0);
      expect(text()).toBe("");
    });

    it("asks for nothing while its view is closed", async () => {
      const h = await mountStored({ pending: NEW, older: [OLD], active: false });
      expect(h.olderReads()).toBe(0);
      expect(text()).toBe("");
    });

    it("asks for nothing on a server without CV routes", async () => {
      const h = await mountStored({ routes: { "GET /profile/cv": reply(404, { detail: "Not Found" }) } });
      expect(h.olderReads()).toBe(0);
      expect(text()).toBe("");
    });

    // 405: an older server where the path only matches DELETE /{id}.
    it.each([404, 405])("still lists the upload when the server has no older list (%s)", async (status) => {
      await mountStored({ pending: NEW, routes: { "GET /profile/cv/older": reply(status, { detail: "no" }) } });
      expect(text()).toContain("new.pdf");
      expect(text()).not.toContain(C.OTHER_CVS_FAILED);
    });

    it("says it could not list them, and retries", async () => {
      const h = await mountStored({
        older: [OLD],
        routes: { "GET /profile/cv/older": reply(500, { detail: "db" }) },
      });
      expect(text()).toContain(C.OTHER_CVS_FAILED);
      h.api.on("GET /profile/cv/older", { cvs: [OLD] });
      await press("retry");
      expect(text()).not.toContain(C.OTHER_CVS_FAILED);
      expect(text()).toContain("older.pdf");
    });

    it("reads again when another view deletes a CV", async () => {
      const h = await mountStored({ older: [OLD] });
      h.server.older = [];
      await act(async () => cvApi.noteDeleted("old1"));
      await waitFor(() => expect(text()).toBe(""));
    });

    it.each(["reload", "noteChange"])("reads again on %s while there is still no current CV", async (call) => {
      const h = await mountStored({ cv: null });
      const before = cvApi.revision;
      h.server.pending = NEW;
      await act(async () => cvApi[call]());
      await flush();
      expect(cvApi.revision).toBe(before + 1);
      expect(cvApi.cv).toBeNull();
      expect(text()).toContain("new.pdf");
    });
  });

  describe("beside the strip", () => {
    const listRow = () => screen.getByText(C.PENDING_CV_TAG).closest(".px-3");
    const previewBoth = async (h) => {
      h.server.pending = NEW; // what the server holds once the upload lands
      await toPreview();
      await waitFor(() => expect(text()).toContain(C.PENDING_CV_TAG));
    };

    it.each([
      ["a current CV", CV],
      ["no current CV", null],
    ])("lists a new upload at once, with %s", async (_n, cv) => {
      const h = await mountStored({ strip: true, cv });
      expect(text()).not.toContain(C.PENDING_CV_TAG);
      await previewBoth(h);
      expect(listRow().textContent).toContain("new.pdf");
    });

    it("closes the preview when its row is used", async () => {
      const h = await mountStored({ strip: true });
      await previewBoth(h);
      await act(async () => fireEvent.click(within(listRow()).getByRole("button", { name: C.PENDING_CV_USE })));
      await flush();
      expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
      expect(cvApi.cv).toEqual(NEW);
      h.removeStrip();
      await flush();
      expect(h.deletes()).toHaveLength(0);
    });

    it("closes the preview when using its row finds it replaced (409)", async () => {
      let h;
      h = await mountStored({
        strip: true,
        routes: {
          "POST /profile/cv/new1/confirm": () => {
            h.server.pending = null;
            return reply(409, { detail: REPLACED });
          },
        },
      });
      await previewBoth(h);
      await act(async () => fireEvent.click(within(listRow()).getByRole("button", { name: C.PENDING_CV_USE })));
      await flush();
      expect(text()).toContain(REPLACED);
      expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
      h.removeStrip();
      await flush();
      expect(h.deletes()).toHaveLength(0);
    });

    it("closes the preview when its row is deleted, and sends one delete", async () => {
      const h = await mountStored({ strip: true });
      await previewBoth(h);
      await deleteOnly();
      expect(text()).not.toContain(C.CV_PREVIEW_HEADING);
      h.removeStrip();
      await flush();
      expect(h.deletes()).toHaveLength(1);
    });
  });

  describe("using the unconfirmed upload", () => {
    const CONFIRM = "POST /profile/cv/new1/confirm";

    it("makes it current, and lists the CV it replaced", async () => {
      const h = await mountStored({ pending: NEW });
      await press(C.PENDING_CV_USE);
      expect(h.api.sent("POST", "/profile/cv/new1/confirm")).toHaveLength(1);
      expect(cvApi.cv).toEqual(NEW);
      await waitFor(() => expect(text()).toContain("old.pdf"));
      expect(text()).not.toContain(C.PENDING_CV_TAG);
      expect(text()).not.toContain("new.pdf");
    });

    it("says an upload the server no longer has, and drops its row (403)", async () => {
      let h;
      h = await mountStored({
        pending: NEW,
        routes: {
          [CONFIRM]: () => {
            h.server.pending = null;
            return reply(403, { detail: "gone" });
          },
        },
      });
      await press(C.PENDING_CV_USE);
      expect(text()).toContain(C.CV_UPLOAD_GONE);
      await waitFor(() => expect(text()).not.toContain("new.pdf"));
      expect(cvApi.cv).toEqual(CV);
    });

    it("drops the row of a gone upload when there is no current CV", async () => {
      let h;
      h = await mountStored({
        cv: null,
        pending: NEW,
        routes: {
          [CONFIRM]: () => {
            h.server.pending = null;
            return reply(403, { detail: "gone" });
          },
        },
      });
      await press(C.PENDING_CV_USE);
      expect(text()).toContain(C.CV_UPLOAD_GONE);
      await waitFor(() => expect(text()).not.toContain("new.pdf"));
      noButton(C.PENDING_CV_USE);
      expect(cvApi.cv).toBeNull();
    });

    it.each([
      ["a current CV", CV],
      ["no current CV", null],
    ])("drops the row of a replaced upload (409), with %s", async (_n, cv) => {
      let h;
      h = await mountStored({
        cv,
        pending: NEW,
        routes: {
          [CONFIRM]: () => {
            h.server.pending = null;
            return reply(409, { detail: REPLACED });
          },
        },
      });
      await press(C.PENDING_CV_USE);
      expect(text()).toContain(REPLACED);
      expect(text()).not.toContain(C.CV_UPLOAD_GONE);
      await waitFor(() => expect(text()).not.toContain("new.pdf"));
      noButton(C.PENDING_CV_USE);
      expect(cvApi.cv).toEqual(cv);
      expect(cvApi.settledCv).toEqual({ id: "new1" });
    });

    // A 409 that left the upload in place: the re-read still lists it.
    it.each([
      [409, "This account is being deleted."],
      [503, "Try later."],
    ])("shows a %s's sentence and keeps the upload", async (status, detail) => {
      await mountStored({ pending: NEW, routes: { [CONFIRM]: reply(status, { detail }) } });
      await press(C.PENDING_CV_USE);
      expect(text()).toContain(detail);
      expect(text()).not.toContain(`${status} ${detail}`);
      expect(cvApi.cv).toEqual(CV);
      expect(button(C.PENDING_CV_USE).disabled).toBe(false);
    });

    it("says the CV may have been saved when the reply is lost", async () => {
      await mountStored({ pending: NEW, routes: { [CONFIRM]: lost } });
      await press(C.PENDING_CV_USE);
      expect(text()).toContain(C.CV_CONFIRM_NO_REPLY);
      expect(button(C.PENDING_CV_USE).disabled).toBe(false);
    });

    it("looks again after a lost reply, and finds it saved", async () => {
      let h;
      h = await mountStored({
        pending: NEW,
        routes: {
          [CONFIRM]: () => {
            h.server.cv = NEW;
            h.server.pending = null;
            return lost();
          },
        },
      });
      await press(C.PENDING_CV_USE);
      await waitFor(() => expect(cvApi.cv).toEqual(NEW));
      await waitFor(() => expect(text()).not.toContain(C.PENDING_CV_TAG));
    });
  });

  describe("deleting one", () => {
    it.each([
      ["upload", { pending: NEW }, C.PENDING_DELETE_CONFIRM],
      ["older CV", { older: [OLD] }, `${C.OLDER_DELETE_CONFIRM} ${C.CV_DELETE_KEEPS_TAILORED}`],
    ])("asks before deleting an %s, and Keep sends nothing", async (_n, held, words) => {
      const h = await mountStored(held);
      click("Delete");
      expect(text()).toContain(words);
      click("Keep");
      expect(text()).not.toContain(words);
      expect(h.deletes()).toHaveLength(0);
    });

    it("cancels an upload only while it is pending, and tells no view of a delete", async () => {
      const h = await mountStored({ pending: NEW });
      await deleteOnly();
      expect(h.deletes().map((c) => c.full)).toEqual(["/profile/cv/new1?pending_only=1"]);
      expect(text()).not.toContain("new.pdf");
      expect(cvApi.deletedCv).toBeNull();
      expect(cvApi.cv).toEqual(CV);
    });

    it("deletes an older CV for good, and names it to the other views", async () => {
      const h = await mountStored({ older: [OLD] });
      await deleteOnly();
      expect(h.deletes().map((c) => c.full)).toEqual(["/profile/cv/old1?older_only=1"]);
      expect(text()).not.toContain("older.pdf");
      expect(cvApi.deletedCv).toEqual({ id: "old1" });
      expect(cvApi.cv).toEqual(CV);
    });

    it("treats a 403 as an older CV already deleted", async () => {
      let h;
      h = await mountStored({
        older: [OLD],
        routes: {
          "DELETE /profile/cv/old1": () => {
            h.server.older = [];
            return reply(403, { detail: "Not your CV" });
          },
        },
      });
      await deleteOnly();
      expect(text()).not.toContain("older.pdf");
      expect(text()).not.toContain("Not your CV");
      expect(cvApi.deletedCv).toEqual({ id: "old1" });
    });

    it("treats a 403 as an upload already gone", async () => {
      let h;
      h = await mountStored({
        pending: NEW,
        routes: {
          "DELETE /profile/cv/new1": () => {
            h.server.pending = null;
            return reply(403, { detail: "Not your CV" });
          },
        },
      });
      await deleteOnly();
      expect(text()).not.toContain("new.pdf");
      expect(text()).not.toContain("Not your CV");
      expect(cvApi.deletedCv).toBeNull();
    });

    it("never deletes a listed CV that has become current", async () => {
      const h = await mountStored({ older: [OLD] });
      h.server.cv = OLD; // uploaded again and confirmed elsewhere
      h.server.older = [];
      await deleteOnly();
      expect(h.deletes()).toHaveLength(0);
      expect(text()).toContain(C.OTHER_CV_IN_USE);
      expect(text()).not.toContain("older.pdf");
      expect(cvApi.cv).toEqual(OLD);
      expect(cvApi.deletedCv).toBeNull();
    });

    it("says an upload confirmed elsewhere was not deleted (204)", async () => {
      let h;
      h = await mountStored({
        pending: NEW,
        routes: {
          "DELETE /profile/cv/new1": () => {
            h.server.cv = NEW;
            h.server.pending = null;
            return reply(204);
          },
        },
      });
      await deleteOnly();
      expect(h.deletes().map((c) => c.full)).toEqual(["/profile/cv/new1?pending_only=1"]);
      expect(text()).toContain(C.OTHER_CV_IN_USE);
      expect(text()).not.toContain(C.PENDING_CV_TAG);
      expect(cvApi.cv).toEqual(NEW);
      expect(cvApi.settledCv).toEqual({ id: "new1" });
      expect(cvApi.deletedCv).toBeNull();
    });

    it.each([
      ["a lost reply", lost],
      ["a 504", () => reply(504, { detail: "timeout" })],
    ])("finds an older CV deleted after %s", async (_n, answer) => {
      let h;
      h = await mountStored({
        older: [OLD],
        routes: {
          "DELETE /profile/cv/old1": () => {
            h.server.older = [];
            return answer();
          },
        },
      });
      await deleteOnly();
      expect(text()).not.toContain("older.pdf");
      expect(text()).not.toContain(C.CV_DELETE_NO_REPLY);
      expect(text()).not.toContain("timeout");
      expect(cvApi.deletedCv).toEqual({ id: "old1" });
    });

    it("does not call an older CV deleted when it can't look after a lost reply", async () => {
      let h;
      h = await mountStored({
        older: [OLD],
        routes: {
          "DELETE /profile/cv/old1": () => {
            h.api.on("GET /profile/cv/older", reply(500, { detail: "db" }));
            return lost();
          },
        },
      });
      await deleteOnly();
      expect(text()).toContain(C.CV_DELETE_NO_REPLY);
      expect(text()).toContain("older.pdf");
      expect(cvApi.deletedCv).toBeNull();
    });

    it("sends no delete when it cannot ask which CV is current", async () => {
      let down = false;
      const h = await mountStored({
        older: [OLD],
        routes: { "GET /profile/cv": () => (down ? reply(503, { detail: "x" }) : { cv: CV }) },
      });
      down = true;
      await deleteOnly();
      expect(h.deletes()).toEqual([]);
      expect(text()).toContain(C.CV_DELETE_NOT_CHECKED);
      expect(text()).toContain("older.pdf");
    });

    it("links to Runs when an unfinished run uses the CV (409)", async () => {
      const h = await mountStored({
        older: [OLD],
        routes: { "DELETE /profile/cv/old1": reply(409, { detail: "A run is still using it." }) },
      });
      await deleteOnly();
      expect(text()).toContain("A run is still using it.");
      expect(text()).toContain("older.pdf");
      expect(cvApi.deletedCv).toBeNull();
      click(C.CV_DELETE_OPEN_RUNS);
      expect(h.onOpenRuns).toHaveBeenCalled();
    });

    // The other 409 (older_only): the CV was uploaded again after the check.
    it.each([
      ["current", "cv"],
      ["waiting to be confirmed", "pending"],
    ])("offers no Runs link when the older CV is %s again (409)", async (_n, slot) => {
      let h;
      h = await mountStored({
        older: [OLD],
        routes: {
          "DELETE /profile/cv/old1": () => {
            h.server[slot] = OLD;
            h.server.older = [];
            return reply(409, { detail: IN_USE_AGAIN });
          },
        },
      });
      await deleteOnly();
      expect(h.deletes().map((c) => c.full)).toEqual(["/profile/cv/old1?older_only=1"]);
      expect(text()).toContain(IN_USE_AGAIN);
      noButton(C.CV_DELETE_OPEN_RUNS);
      expect(cvApi.deletedCv).toBeNull();
      expect(cvApi.cv).toEqual(slot === "cv" ? OLD : CV);
      // Listed again only as the upload waiting, never as an older CV.
      if (slot === "cv") expect(text()).not.toContain("older.pdf");
      else expect(row(/older\.pdf/).textContent).toContain(C.PENDING_CV_TAG);
    });

    it("offers no Runs link for a 409 when it cannot read which kind it is", async () => {
      let h;
      h = await mountStored({
        older: [OLD],
        routes: {
          "DELETE /profile/cv/old1": () => {
            h.api.on("GET /profile/cv?with_pending=1", reply(500, { detail: "db" }));
            return reply(409, { detail: "A run is still using it." });
          },
        },
      });
      await deleteOnly();
      expect(text()).toContain("A run is still using it.");
      expect(text()).toContain("older.pdf");
      noButton(C.CV_DELETE_OPEN_RUNS);
      expect(cvApi.deletedCv).toBeNull();
    });

    // No clear answer, and the CV is in use or waiting again: the older list
    // lacks it, which must not read as deleted.
    it.each([
      ["current", "cv", "a lost reply", lost, C.CV_DELETE_NO_REPLY],
      ["current", "cv", "a 504", () => reply(504, { detail: "timeout" }), "timeout"],
      ["waiting to be confirmed", "pending", "a lost reply", lost, C.CV_DELETE_NO_REPLY],
      ["waiting to be confirmed", "pending", "a 504", () => reply(504, { detail: "timeout" }), "timeout"],
    ])("does not call an older CV deleted when it is %s again (%s slot) after %s", async (_s, slot, _n, answer, words) => {
      let h;
      h = await mountStored({
        older: [OLD],
        routes: {
          "DELETE /profile/cv/old1": () => {
            h.server[slot] = OLD;
            h.server.older = [];
            return answer();
          },
        },
      });
      await deleteOnly();
      expect(h.deletes()).toHaveLength(1);
      expect(cvApi.deletedCv).toBeNull();
      expect(text()).toContain(words);
      noButton(C.CV_DELETE_OPEN_RUNS);
      expect(cvApi.cv).toEqual(slot === "cv" ? OLD : CV);
      if (slot === "pending") expect(row(/older\.pdf/).textContent).toContain(C.PENDING_CV_TAG);
    });

    it.each([
      ["a 503's sentence", reply(503, { detail: "Try later." }), "Try later."],
      ["that a lost reply may mean it was not deleted", lost, C.CV_DELETE_NO_REPLY],
    ])("shows %s, with no Runs link, and keeps the CV", async (_n, answer, words) => {
      await mountStored({ older: [OLD], routes: { "DELETE /profile/cv/old1": answer } });
      await deleteOnly();
      expect(text()).toContain(words);
      expect(text()).toContain("older.pdf");
      expect(cvApi.deletedCv).toBeNull();
      noButton(C.CV_DELETE_OPEN_RUNS);
      expect(button("Delete").disabled).toBe(false);
    });
  });
});
