import React, { useEffect, useState } from "react";
import { useAuth } from "../AuthContext.jsx";
import { get, post, del, download } from "../api.js";
import { useFetch } from "../useFetch.js";
import { shownBatch } from "../shownSecret.js";
import { POLICY, length } from "../policy.js";
import { canRunLive, countsRuns } from "../roles.js";
import {
  TOPUP_HELP, TOPUP_SENT, RUNS_TONE, runOutcome,
  SAVED_CVS_HEADING, SAVED_CVS_HELP, SAVED_CV_EDITED, SAVED_CV_DRAFT,
  FINAL_DELETE_SAVED, FINAL_DELETE_CONFIRM, FINAL_DELETE_CONFIRM_ERASED, finalDeleteFailed, tooManyAttempts,
  EXPORT_HEADING, EXPORT_HELP, EXPORT_BUTTON, EXPORT_BUSY, NO_RUNS_HEADING,
  PASSWORDS_DIFFER, PASSWORD_HEADING, PASSWORD_ADMIN_TOKEN, PASSWORD_USE_SESSION,
  PASSWORD_UNAVAILABLE, sessionEnds, SECRET_BEFORE_PASSWORD,
  SET_PASSWORD_HEADING, setPasswordHelp, passwordWasSet, SET_PASSWORD_NO_REPLY,
  signUpPasswordHint, passwordTooShort, passwordTooLong,
  DELETE_ACCOUNT_HEADING, DELETE_ACCOUNT_BUTTON, DELETE_ACCOUNT_WARNING, DELETE_ACCOUNT_LOSES_EDIT,
  DELETE_ACCOUNT_PASSWORD, DELETE_ACCOUNT_TOKEN, DELETE_ACCOUNT_YES, DELETE_ACCOUNT_BUSY, DELETE_ACCOUNT_NO_REPLY,
} from "../copy.js";
import Failed from "./Failed.jsx";
import CvStrip from "./CvStrip.jsx";
import StoredCvs from "./StoredCvs.jsx";
import { useCv } from "../CvContext.jsx";
import { hasUnsavedEdit } from "../unsavedEdit.js";

const Row = ({ label, children }) => (
  <div className="flex gap-2 py-0.5 text-[12px]">
    <span className="text-[#5c5f66] w-32 shrink-0">{label}</span>
    <span className="text-[#d7d9de] min-w-0">{children}</span>
  </div>
);

// The caller's saved CVs: one row per run whose approved CV is still on the
// server (`saved`), with both downloads and a delete. A download takes the saved
// file's own name (`export_names`, DEC-292); an older server sends none, and then
// it is named after the run.
function SavedCvs({ runs, reload }) {
  const saved = runs.filter((r) => r.saved);
  const [confirmId, setConfirmId] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  if (saved.length === 0) return null;

  const fetchFile = async (r, fmt) => {
    setError(null);
    try {
      await download(`/runs/${r.id}/document?fmt=${fmt}`, r.export_names?.[fmt] || `cv-${r.id}.${fmt}`);
    } catch (err) {
      setError(err.detail || err.message || "download failed");
    }
  };

  const remove = async (r) => {
    setBusy(true);
    setError(null);
    try {
      await del(`/runs/${r.id}/document`);
    } catch (err) {
      // 404 reads the same as "already gone", which is what was asked for.
      if (err.status !== 404) {
        setError(finalDeleteFailed(err.detail || err.message || "try again"));
        setBusy(false);
        return;
      }
    }
    setConfirmId(null);
    setBusy(false);
    reload();
  };

  const small =
    "px-2 py-0.5 rounded border border-[#26282e] text-[11px] text-[#85888f] hover:text-[#d7d9de] hover:border-[#3a3d44] disabled:opacity-40";
  return (
    <div>
      <div className="text-[12px] text-[#85888f] mb-1">{SAVED_CVS_HEADING}</div>
      <div className="text-[11px] text-[#5c5f66] mb-2">{SAVED_CVS_HELP}</div>
      <div className="border border-[#26282e] bg-[#131518] rounded">
        {saved.map((r) => (
          <div key={r.id} className="px-3 py-2 text-[12px] border-b border-[#26282e] last:border-b-0">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <span className="text-[#85888f]">{r.id}</span>
              <span className="text-[#85888f]">{r.started?.slice(0, 16).replace("T", " ")}</span>
              <span className="text-[#5c5f66]">{r.review?.edited ? SAVED_CV_EDITED : SAVED_CV_DRAFT}</span>
              <span className="flex-1" />
              {confirmId === r.id ? null : (
                <span className="flex gap-1.5">
                  <button onClick={() => fetchFile(r, "md")} className={small}>.md</button>
                  <button onClick={() => fetchFile(r, "txt")} className={small}>.txt</button>
                  <button onClick={() => { setConfirmId(r.id); reload(); /* a run erased since changes the wording */ }} className={small}>Delete</button>
                </span>
              )}
            </div>
            {confirmId === r.id && (
              <div className="flex flex-wrap items-center gap-3 mt-1.5">
                <span className="text-[#e8b44c]">{r.cv_erased_at ? FINAL_DELETE_CONFIRM_ERASED : FINAL_DELETE_CONFIRM}</span>
                <button
                  disabled={busy}
                  onClick={() => remove(r)}
                  className="px-2 py-0.5 rounded border border-[#f87171]/40 text-[11px] text-[#f87171] hover:bg-[#f87171]/10 disabled:opacity-40"
                >
                  {busy ? "deleting…" : FINAL_DELETE_SAVED}
                </button>
                <button disabled={busy} onClick={() => setConfirmId(null)} className={small}>Keep</button>
              </div>
            )}
          </div>
        ))}
      </div>
      {error && <div className="text-[12px] text-[#f87171] mt-2">{error}</div>}
    </div>
  );
}

// "Export my data": GET /me/export answers a zip, fetched with the bearer like
// any download. 413 (too large to build in one file) and the rest show the
// server's sentence. Dated, so two exports don't overwrite each other.
// bare: the button alone, for the delete confirmation.
function ExportData({ bare = false }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      await download("/me/export", `agentic-data-${new Date().toISOString().slice(0, 10)}.zip`);
    } catch (err) {
      setError(err.detail || err.message || "could not export");
    } finally {
      setBusy(false);
    }
  };
  return (
    <div>
      {!bare && (
        <>
          <div className="text-[12px] text-[#85888f] mb-1">{EXPORT_HEADING}</div>
          <div className="text-[11px] text-[#5c5f66] mb-2">{EXPORT_HELP}</div>
        </>
      )}
      <button
        type="button"
        onClick={run}
        disabled={busy}
        className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] text-[12px] hover:text-[#d7d9de] hover:border-[#3a3d44] disabled:opacity-40"
      >
        {busy ? EXPORT_BUSY : EXPORT_BUTTON}
      </button>
      {error && <div className="text-[12px] text-[#f87171] mt-2">{error}</div>}
    </div>
  );
}

// Changing the password of a password sign-in. The server ends every session of
// the account, this one included, so on success AuthContext drops the credential
// and the sign-in form says why.
function ChangePassword({ expiresAt }) {
  const { changePassword } = useAuth();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [warnedFor, setWarnedFor] = useState(0); // shownBatch() last warned about

  const submit = async (e) => {
    e.preventDefault();
    setError(null);
    if (next !== again) return setError(PASSWORDS_DIFFER);
    // A change signs out, and a new token still on the Admin page would go with
    // it: say so once, and go ahead on the second press.
    if (shownBatch() && shownBatch() !== warnedFor) return setWarnedFor(shownBatch());
    setWarnedFor(0); // each attempt that goes ahead asks again next time
    setBusy(true);
    try {
      await changePassword(current, next);
      setCurrent("");
      setNext("");
      setAgain("");
    } catch (err) {
      // 400 carries a plain reason (too many wrong current passwords also ends
      // the session; changePassword checks). 429: too many guesses — never a
      // sign-out, say how long.
      setError(err.status === 429 ? tooManyAttempts(err.retryAfter) : err.detail || err.message || "could not change the password");
    } finally {
      setBusy(false);
    }
  };

  const INPUT =
    "w-full bg-[#0b0c0e] border border-[#26282e] rounded p-1.5 text-[12px] text-[#d7d9de] outline-none focus:border-[#3a3d44]";
  return (
    <form onSubmit={submit} className="border border-[#26282e] bg-[#131518] rounded p-4 space-y-2">
      <div className="text-[12px] text-[#85888f]">{PASSWORD_HEADING}</div>
      {expiresAt && (
        <div className="text-[11px] text-[#5c5f66]">{sessionEnds(new Date(expiresAt).toLocaleString())}</div>
      )}
      <input type="password" autoComplete="current-password" value={current}
        onChange={(e) => setCurrent(e.target.value)} placeholder="current password" className={INPUT} />
      <input type="password" autoComplete="new-password" value={next}
        onChange={(e) => setNext(e.target.value)} placeholder="new password" className={INPUT} />
      <input type="password" autoComplete="new-password" value={again}
        onChange={(e) => setAgain(e.target.value)} placeholder="new password again" className={INPUT} />
      <button type="submit" disabled={busy || !current || !next || !again}
        className="px-4 py-1.5 rounded border border-[#26282e] text-[#d7d9de] text-[13px] hover:bg-[#17191d] disabled:opacity-40">
        {busy ? "changing…" : "Change password"}
      </button>
      {warnedFor !== 0 && warnedFor === shownBatch() && <div className="text-[12px] text-[#e8b44c]">{SECRET_BEFORE_PASSWORD}</div>}
      {error && <div className="text-[12px] text-[#f87171]">{error}</div>}
    </form>
  );
}

// The first password of an account signed in with a token. It ends no sign-in,
// so the person stays where they are; what happens next is the parent's to say,
// since this form goes away once the account has a password. `onDone(text,
// tone)`: re-read the account and show `text`.
function SetPassword({ name, onDone }) {
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [policy, setPolicy] = useState(POLICY);

  useEffect(() => {
    get("/user/policy")
      .then((p) => setPolicy({ ...POLICY, ...p }))
      .catch(() => {});
  }, []);

  const submit = async (e) => {
    e.preventDefault();
    if (busy) return;
    setError(null);
    if (length(next) < policy.password_min) return setError(passwordTooShort(policy.password_min));
    if (length(next) > policy.password_max) return setError(passwordTooLong(policy.password_max));
    if (next !== again) return setError(PASSWORDS_DIFFER);
    setBusy(true);
    try {
      // Not AuthContext.changePassword: nothing is being changed, and no
      // sign-in ends.
      await post("/user/password", { new: next });
      setNext("");
      setAgain("");
      onDone(passwordWasSet(name), "ok");
    } catch (err) {
      // 409: one was set meanwhile. Status 0: the answer was lost. Both are
      // settled by reading the account again, and said by the parent: that read
      // may take this form away.
      if (err.status === 409) onDone(err.detail, "warn");
      else if (err.status === 0) onDone(SET_PASSWORD_NO_REPLY, "warn");
      else setError(err.status === 429 ? tooManyAttempts(err.retryAfter) : err.detail || err.message || "could not set the password");
    } finally {
      setBusy(false);
    }
  };

  const INPUT =
    "w-full bg-[#0b0c0e] border border-[#26282e] rounded p-1.5 text-[12px] text-[#d7d9de] outline-none focus:border-[#3a3d44]";
  return (
    <form onSubmit={submit} className="border border-[#26282e] bg-[#131518] rounded p-4 space-y-2">
      <div className="text-[12px] text-[#85888f]">{SET_PASSWORD_HEADING}</div>
      <div className="text-[11px] text-[#5c5f66]">{setPasswordHelp(name)}</div>
      {/* For password managers: which account the new password belongs to. */}
      <input type="text" autoComplete="username" value={name} readOnly className="hidden" />
      <input type="password" autoComplete="new-password" value={next}
        onChange={(e) => setNext(e.target.value)} placeholder="new password" className={INPUT} />
      <div className="text-[11px] text-[#5c5f66]">{signUpPasswordHint(policy.password_min)}</div>
      <input type="password" autoComplete="new-password" value={again}
        onChange={(e) => setAgain(e.target.value)} placeholder="new password again" className={INPUT} />
      <button type="submit" disabled={busy || !next || !again}
        className="px-4 py-1.5 rounded border border-[#26282e] text-[#d7d9de] text-[13px] hover:bg-[#17191d] disabled:opacity-40">
        {busy ? "setting…" : "Set password"}
      </button>
      {error && <div className="text-[12px] text-[#f87171]">{error}</div>}
    </form>
  );
}

// The password half of the account, read from the one /me route that matches the
// role (the other answers 403, which the server writes to its audit log). It is
// extra: if it can't be read it hides (route not there) or says so, and nothing
// else on this page depends on it.
function PasswordSection({ active, admin, name }) {
  const [me, setMe] = useState(null);
  const [failed, setFailed] = useState(false);
  const [note, setNote] = useState(null); // {text, tone}: what setting a first password came to

  const load = () => {
    setFailed(false);
    const read = admin ? get("/admin/me") : get("/user/me");
    read.then(setMe).catch((err) => {
      setMe(null);
      setFailed(err.status !== 404);
    });
  };

  useEffect(() => {
    if (!active) return;
    setNote(null);
    load();
  }, [active]);

  const done = (text, tone) => {
    setNote(text ? { text, tone } : null);
    load();
  };

  const line = "text-[11px] text-[#5c5f66]";
  const body = () => {
    if (failed)
      return (
        <div className={line}>
          {PASSWORD_UNAVAILABLE}{" "}
          <button onClick={load} className="underline hover:text-[#d7d9de]">retry</button>
        </div>
      );
    if (!me) return null;
    if (me.via === "session") return <ChangePassword expiresAt={me.expires_at} />;
    // The server's admin token has no password. A user's token may belong to an
    // account that has one; without one they can set the first.
    if (me.via === "admin_token") return <div className={line}>{PASSWORD_ADMIN_TOKEN}</div>;
    if (me.has_password) return <div className={line}>{PASSWORD_USE_SESSION}</div>;
    return admin ? null : <SetPassword name={name} onDone={done} />;
  };

  return (
    <>
      {note && (
        <div className={`text-[12px] ${note.tone === "ok" ? "text-[#4ade80]" : "text-[#e8b44c]"}`}>{note.text}</div>
      )}
      {body()}
    </>
  );
}

// Deleting your own account. Never one click: opening it asks the server how you
// signed in, which decides what you must type again. The last block on the page.
function DeleteAccount({ active }) {
  const { deleteAccount, hasSalvagedEdit } = useAuth();
  const [via, setVia] = useState(null); // "session" | "token" once opened
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  // Leaving the page closes it: a typed password shouldn't wait in a hidden view.
  useEffect(() => {
    if (!active) close();
  }, [active]);

  const close = () => {
    setVia(null);
    setValue("");
    setError(null);
  };

  const open = async () => {
    setError(null);
    try {
      const me = await get("/user/me");
      setVia(me.via === "session" ? "session" : "token");
    } catch (err) {
      setError(err.detail || err.message);
    }
  };

  const submit = async (e) => {
    e.preventDefault();
    if (busy || !value) return;
    setBusy(true);
    setError(null);
    try {
      await deleteAccount(via === "session" ? { password: value } : { token: value.trim() });
    } catch (err) {
      setError(
        err.unsure ? DELETE_ACCOUNT_NO_REPLY
          : err.status === 429 ? tooManyAttempts(err.retryAfter)
          : err.detail || err.message
      );
    } finally {
      setBusy(false);
    }
  };

  const button = "px-3 py-1 rounded border text-[12px] disabled:opacity-40";
  const danger = `${button} border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10`;
  return (
    <div>
      <div className="text-[12px] text-[#85888f] mb-1">{DELETE_ACCOUNT_HEADING}</div>
      {!via ? (
        <button type="button" onClick={open} className={danger}>{DELETE_ACCOUNT_BUTTON}</button>
      ) : (
        <form onSubmit={submit} className="border border-[#f87171]/40 bg-[#131518] rounded p-4 space-y-2">
          <p className="text-[12px] text-[#e8b44c]">{DELETE_ACCOUNT_WARNING}</p>
          {(hasUnsavedEdit() || hasSalvagedEdit) && (
            <p className="text-[12px] text-[#e8b44c]">⚑ {DELETE_ACCOUNT_LOSES_EDIT}</p>
          )}
          <ExportData bare />
          <label className="block">
            <span className="block text-[12px] text-[#85888f] mb-1">
              {via === "session" ? DELETE_ACCOUNT_PASSWORD : DELETE_ACCOUNT_TOKEN}
            </span>
            <input
              type="password"
              autoComplete={via === "session" ? "current-password" : "off"}
              value={value}
              onChange={(e) => setValue(e.target.value)}
              className="w-full bg-[#0b0c0e] border border-[#26282e] rounded p-1.5 text-[12px] text-[#d7d9de] outline-none focus:border-[#3a3d44]"
            />
          </label>
          <div className="flex flex-wrap items-center gap-2">
            <button type="submit" disabled={busy || !value} className={danger}>
              {busy ? DELETE_ACCOUNT_BUSY : DELETE_ACCOUNT_YES}
            </button>
            <button type="button" disabled={busy} onClick={close} className={`${button} border-[#26282e] text-[#85888f] hover:text-[#d7d9de]`}>
              Keep my account
            </button>
          </div>
        </form>
      )}
      {error && <div className="text-[12px] text-[#f87171] mt-2">{error}</div>}
    </div>
  );
}

// Your own page: who you are, what you have left, and what you have run.
// Named "Account" rather than "Profile" — "Build Profile" already means the
// career profile you feed the knowledge base, a different thing entirely.
export default function Account({ active, onNavigate }) {
  const { identity, requestMore, refresh } = useAuth();
  // ?mine=1: the admin's full list is recorded as a read of other accounts.
  const { data, error, reload } = useFetch("/runs?mine=1", { active, once: false });
  const [asking, setAsking] = useState(false);
  const [asked, setAsked] = useState(false);
  const [askError, setAskError] = useState(null);

  // An approved top-up lands on this same token, but nothing tells the page.
  // Re-read the identity each time Account opens, so the new runs show here
  // (and in the header).
  useEffect(() => {
    if (active) refresh();
  }, [active]);

  // The count moved (a top-up arrived, or a run was spent): an earlier "request
  // sent" no longer describes this account.
  const runsLeft = identity?.runs_remaining;
  useEffect(() => setAsked(false), [runsLeft]);
  // Deleting the CV marks the runs it erased; the saved-CV rows below read that.
  const { deletedCv } = useCv();
  useEffect(() => {
    if (deletedCv) reload();
  }, [deletedCv, reload]);

  if (!identity) return null;

  const left = identity.runs_remaining;
  const isAdmin = identity.role === "admin";
  const exhausted = countsRuns(identity) && left === 0;

  const askForMore = async () => {
    setAsking(true);
    setAskError(null);
    try {
      await requestMore("Ran out of runs — requesting more.");
      setAsked(true);
    } catch (err) {
      // 400s carry a plain reason ("…already awaiting review"): show it as is.
      setAskError(err.detail || err.message || "could not send the request");
    } finally {
      setAsking(false);
    }
  };

  // This page is about your own runs: no download or delete of another account's
  // here. A server without ?mine=1 still sends the admin every row, so filter.
  const runs = (data?.runs || []).filter((r) => r.mine !== false);

  return (
    <div className="p-4 md:p-6 max-w-3xl space-y-4">
      <div className="flex items-baseline justify-between">
        <h1 className="text-[15px] text-[#d7d9de]">Account</h1>
        <span className="text-[11px] text-[#5c5f66]">your access and your run history</span>
      </div>

      <div className="border border-[#26282e] bg-[#131518] rounded p-4">
        <Row label="signed in as">{identity.identifier}</Row>
        <Row label="role">{identity.role}</Row>
        {/* Not shown to someone whose runs are all free demo runs. */}
        {canRunLive(identity) && (
          <Row label="runs remaining">
            {isAdmin ? "unlimited" : left == null ? "—" : left}
          </Row>
        )}
      </div>

      <PasswordSection active={active} admin={isAdmin} name={identity.identifier} />

      <div>
        <div className="text-[12px] text-[#85888f] mb-2">Your CV</div>
        <div className="border border-[#26282e] bg-[#131518] rounded p-4">
          <CvStrip allowDelete onOpenRuns={() => onNavigate("runs")} />
        </div>
      </div>

      <StoredCvs active={active} onOpenRuns={() => onNavigate("runs")} />

      {exhausted && (
        <div className="border border-[#e8b44c]/40 bg-[#131518] rounded p-4">
          <div className="text-[12px] text-[#e8b44c] mb-1">{NO_RUNS_HEADING}</div>
          {asked ? (
            <p className="text-[12px] text-[#85888f]">{TOPUP_SENT}</p>
          ) : (
            <>
              <p className="text-[12px] text-[#85888f]">{TOPUP_HELP}</p>
              <button
                onClick={askForMore}
                disabled={asking}
                className="mt-3 px-4 py-1.5 rounded border border-[#e8b44c]/40 text-[#e8b44c] text-[13px] hover:bg-[#e8b44c]/10 disabled:opacity-40"
              >
                {asking ? "sending…" : "Request more runs"}
              </button>
            </>
          )}
          {askError && <div className="text-[12px] text-[#f87171] mt-2">{askError}</div>}
        </div>
      )}

      {!error && data && <SavedCvs runs={runs} reload={reload} />}

      <ExportData />

      <div>
        <div className="text-[12px] text-[#85888f] mb-2">Your runs</div>
        {error ? (
          <Failed error={error} onRetry={reload} what="load your runs" />
        ) : !data ? (
          <div className="text-[12px] text-[#5c5f66]">loading…</div>
        ) : runs.length === 0 ? (
          <div className="text-[12px] text-[#5c5f66] border border-[#26282e] rounded p-4">
            no runs yet — start one from Pipeline
          </div>
        ) : (
          <div className="border border-[#26282e] bg-[#131518] rounded">
            {runs.slice(0, 10).map((r) => (
              <div
                key={r.id}
                className="grid grid-cols-[64px_minmax(0,1fr)_96px] md:grid-cols-[80px_150px_70px_1fr] gap-2 px-3 py-2 text-[12px] border-b border-[#26282e] last:border-b-0"
              >
                <span className="text-[#85888f]">{r.id}</span>
                <span className="text-[#85888f]">
                  {r.started?.slice(0, 16).replace("T", " ")}
                </span>
                <span className="hidden md:block text-[#85888f]">{r.mode}</span>
                <span className={RUNS_TONE[runOutcome(r).tone]}>{runOutcome(r).text}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      {!isAdmin && <DeleteAccount active={active} />}
    </div>
  );
}
