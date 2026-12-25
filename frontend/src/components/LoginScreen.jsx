import React, { useEffect, useState } from "react";
import { useAuth } from "../AuthContext.jsx";
import { get } from "../api.js";
import { POLICY, length } from "../policy.js";
import {
  loginThrottled, tooManyAttempts, SESSION_ENDED, PASSWORD_CHANGED,
  SIGN_IN_APPROVAL_NOTE, SIGN_UP_SENT, SIGN_UP_TOKEN_NOTE, signUpNameHint, signUpPasswordHint,
  nameTooLong, passwordTooShort, passwordTooLong, PASSWORDS_DIFFER,
  WRONG_NAME_OR_PASSWORD, TOKEN_REFUSED, SIGN_IN_NOT_OFFERED, SIGN_IN_UNREACHABLE, SALVAGED_SIGN_IN,
  SIGNED_IN_ELSEWHERE, SIGNED_IN_ELSEWHERE_KEPT, ACCOUNT_DELETED, ACCOUNT_NOT_CONFIRMED,
} from "../copy.js";

// A bare "404 Not Found" under a login box tells nobody anything.
function describe(err, mode) {
  if (err.status === 429)
    return mode === "create" ? tooManyAttempts(err.retryAfter) : loginThrottled(err.retryAfter);
  // The server's one fixed sentence for a password; never say which half was wrong.
  if (err.status === 401) return mode === "token" ? TOKEN_REFUSED : err.detail || WRONG_NAME_OR_PASSWORD;
  if (err.status === 404) return SIGN_IN_NOT_OFFERED;
  if (err.status === 0) return SIGN_IN_UNREACHABLE;
  // 400, 422, 503: the server's own sentence, without the status number.
  return err.detail || err.message || "something went wrong";
}

const INPUT =
  "w-full bg-[#0b0c0e] border border-[#26282e] rounded p-2 text-[13px] text-[#d7d9de] outline-none focus:border-[#3a3d44]";

// No password box has a maxLength: the browser would cut a longer paste without
// saying so, and the cut text is not the person's password.
function Field({ label, hint, children }) {
  return (
    <label className="block mt-3 first:mt-0">
      <span className="block text-[12px] text-[#85888f] mb-1">{label}</span>
      {children}
      {hint && <span className="block text-[11px] text-[#5c5f66] mt-1">{hint}</span>}
    </label>
  );
}

function Submit({ disabled, busy, working, children }) {
  return (
    <button
      type="submit"
      disabled={busy || disabled}
      className="mt-3 w-full px-4 py-1.5 rounded bg-[#d7d9de] text-[#0b0c0e] text-[13px] hover:bg-white disabled:opacity-40"
    >
      {busy ? working : children}
    </button>
  );
}

function ModeLink({ onClick, disabled, children }) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      className="mt-2 w-full text-[12px] text-[#5c5f66] hover:text-[#d7d9de] disabled:opacity-40"
    >
      {children}
    </button>
  );
}

// One form for sign-in and create-account, switched by a link; a pasted token
// and the admin password are the two side doors.
export default function LoginScreen() {
  const { login, userLogin, adminLogin, register, ended, hasSalvagedEdit } = useAuth();
  // "signin" | "create" | "token" | "admin". After a sign-in ended, open on the
  // form it came from.
  const [mode, setMode] = useState(() =>
    ended?.kind === "admin" ? "admin" : ended?.kind === "token" ? "token" : "signin"
  );
  const [name, setName] = useState("");
  const [username, setUsername] = useState(""); // admin
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  const [token, setTokenValue] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [sent, setSent] = useState(false);
  const [policy, setPolicy] = useState(POLICY);

  // This can arrive after the screen is up (a delete that answers after a log out).
  useEffect(() => {
    if (ended?.reason === "unconfirmed") setMode(ended.kind === "token" ? "token" : "signin");
  }, [ended]);

  useEffect(() => {
    if (mode !== "create") return;
    get("/user/policy")
      .then((p) => setPolicy({ ...POLICY, ...p }))
      .catch(() => {});
  }, [mode]);

  const switchTo = (next) => {
    setMode(next);
    setError(null);
    setSent(false);
    setPassword("");
    setAgain("");
  };

  // Only what the sign-up rules say. Signing in is never checked here: the rules
  // apply to new accounts, and an older password may not meet them.
  const createProblem = () => {
    if (length(name.trim()) > policy.name_max) return nameTooLong(policy.name_max);
    if (length(password) < policy.password_min) return passwordTooShort(policy.password_min);
    if (length(password) > policy.password_max) return passwordTooLong(policy.password_max);
    if (password !== again) return PASSWORDS_DIFFER;
    return null;
  };

  const submit = async (e) => {
    e.preventDefault();
    if (busy) return;
    setError(null);
    setSent(false);
    if (mode === "create") {
      const problem = createProblem();
      if (problem) return setError(problem);
    }
    setBusy(true);
    try {
      if (mode === "signin") await userLogin(name.trim(), password);
      else if (mode === "admin") await adminLogin(username.trim(), password);
      else if (mode === "token") await login(token.trim());
      else {
        await register(name.trim(), password, note.trim());
        // Never signs in: back to the sign-in form, with what happens next.
        setNote("");
        switchTo("signin");
        setSent(true);
      }
    } catch (err) {
      setError(describe(err, mode));
    } finally {
      setBusy(false);
    }
  };

  const changed = ended?.reason === "password";
  // With an edit kept, don't say "reload": that would drop it (SALVAGED_SIGN_IN).
  const detail = hasSalvagedEdit && ended?.detail === SIGNED_IN_ELSEWHERE ? SIGNED_IN_ELSEWHERE_KEPT : ended?.detail;
  const deleted = ended?.reason === "deleted";
  const banner = !ended ? null : deleted ? ACCOUNT_DELETED : ended.reason === "unconfirmed" ? ACCOUNT_NOT_CONFIRMED : changed ? PASSWORD_CHANGED : detail || SESSION_ENDED[ended.kind];

  return (
    <div className="min-h-screen flex items-center justify-center bg-[#0b0c0e] py-6">
      <div className="w-[380px] max-w-full px-4">
        <div className="mb-6">
          <div className="text-[#d7d9de] font-semibold tracking-wide">AGENTIC</div>
          <div className="text-[11px] text-[#5c5f66] mt-0.5">cv · cover letter pipeline</div>
        </div>

        {banner && (
          <div
            className={`border bg-[#131518] rounded p-3 mb-3 text-[12px] ${
              changed || deleted ? "border-[#4ade80]/40 text-[#4ade80]" : "border-[#e8b44c]/40 text-[#e8b44c]"
            }`}
          >
            {banner}
          </div>
        )}

        {/* No CV text and no name here: anyone at this screen can read it. */}
        {hasSalvagedEdit && (
          <div className="border border-[#e8b44c]/40 bg-[#131518] rounded p-3 mb-3 text-[12px] text-[#e8b44c]">
            ⚑ {SALVAGED_SIGN_IN}
          </div>
        )}

        <form onSubmit={submit} className="border border-[#26282e] bg-[#131518] rounded p-5">
          {sent && <p className="text-[12px] text-[#4ade80] mb-3">{SIGN_UP_SENT}</p>}

          {/* Keyed by mode, so each form gets fresh inputs and its own autofocus. */}
          <div key={mode}>
            {mode === "signin" ? (
              <>
                <Field label="Name">
                  <input value={name} onChange={(e) => setName(e.target.value)} autoComplete="username" autoFocus className={INPUT} />
                </Field>
                <Field label="Password">
                  <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" className={INPUT} />
                </Field>
                <Submit busy={busy} working="checking…" disabled={!name.trim() || !password}>Sign in</Submit>
                <p className="mt-2 text-[11px] text-[#5c5f66]">{SIGN_IN_APPROVAL_NOTE}</p>
                <ModeLink disabled={busy} onClick={() => switchTo("create")}>no account? create one</ModeLink>
                <ModeLink disabled={busy} onClick={() => switchTo("token")}>sign in with an access token</ModeLink>
                <ModeLink disabled={busy} onClick={() => switchTo("admin")}>admin sign-in</ModeLink>
              </>
            ) : mode === "create" ? (
              <>
                <Field label="Your name" hint={signUpNameHint(policy.name_charset, policy.name_max)}>
                  <input value={name} onChange={(e) => setName(e.target.value)} autoComplete="username" autoFocus className={INPUT} />
                </Field>
                <Field label="Password" hint={signUpPasswordHint(policy.password_min)}>
                  <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="new-password" className={INPUT} />
                </Field>
                <Field label="Password again">
                  <input type="password" value={again} onChange={(e) => setAgain(e.target.value)} autoComplete="new-password" className={INPUT} />
                </Field>
                <Field label="Note for the admin (optional)">
                  <textarea value={note} onChange={(e) => setNote(e.target.value)} rows={3} className={INPUT} />
                </Field>
                <Submit busy={busy} working="sending…" disabled={!name.trim() || !password || !again}>Create account</Submit>
                <ModeLink disabled={busy} onClick={() => switchTo("signin")}>already have an account? sign in</ModeLink>
                <p className="mt-2 text-[11px] text-[#5c5f66]">{SIGN_UP_TOKEN_NOTE}</p>
              </>
            ) : mode === "token" ? (
              <>
                <Field label="Access token">
                  <input type="password" value={token} onChange={(e) => setTokenValue(e.target.value)} placeholder="paste the token you were issued" autoFocus className={INPUT} />
                </Field>
                <Submit busy={busy} working="checking…" disabled={!token.trim()}>Sign in</Submit>
                <ModeLink disabled={busy} onClick={() => switchTo("signin")}>← back to name and password</ModeLink>
              </>
            ) : (
              <>
                <Field label="Admin username">
                  <input value={username} onChange={(e) => setUsername(e.target.value)} maxLength={64} autoComplete="username" autoFocus className={INPUT} />
                </Field>
                <Field label="Password">
                  <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" className={INPUT} />
                </Field>
                <Submit busy={busy} working="checking…" disabled={!username.trim() || !password}>Sign in as admin</Submit>
                <ModeLink disabled={busy} onClick={() => switchTo("signin")}>← back to name and password</ModeLink>
                <ModeLink disabled={busy} onClick={() => switchTo("token")}>use the admin token instead</ModeLink>
              </>
            )}
          </div>

          {error && <div className="text-[12px] text-[#f87171] mt-3">{error}</div>}
        </form>
      </div>
    </div>
  );
}
