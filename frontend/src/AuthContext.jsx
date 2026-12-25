import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { get, post, setToken, setUnauthorizedHandler } from "./api.js";
import { unsavedEditTexts } from "./unsavedEdit.js";
import { keepLostNames } from "./shownSecret.js";
import { runSignOutHooks } from "./signOut.js";
import { SIGNED_OUT_ELSEWHERE, SIGNED_IN_ELSEWHERE } from "./copy.js";

// The one stored credential: a pasted access token, or the session a password
// sign-in handed out. All are sent as the same bearer header.
const STORAGE_KEY = "agentic.token";
// What the stored credential is: "user" or "admin" for a password session,
// "admin_token" for the server's admin token, absent for a user's pasted token.
// It picks the wording and the form shown when the credential stops working, and
// who a kept CV edit belongs to; never what the page is allowed to do.
const KIND_KEY = "agentic.session_kind";
// Before B9, "an admin password session" was stored here. Still read; removed at
// the next write.
const OLD_ADMIN_FLAG = "agentic.admin_session";
// A kept edit's owner key for the admin token. No admin username can be this
// (they may not contain ":"), though one may be called "admin" like the token.
const TOKEN_ADMIN_KEY = "admin::token";
const AuthContext = createContext(null);

export function useAuth() {
  return useContext(AuthContext);
}

// Which account an identity belongs to. Every admin shares one profile_id on the
// server, so admins are told apart by name. Users go by profile_id, which stays
// when their token_id changes (a password session reports the account's newest
// token).
export function accountKey(who) {
  if (!who) return null;
  if (who.role === "admin") return `admin:${who.identifier}`;
  return who.profile_id ?? who.token_id ?? who.identifier;
}

// Browser storage can throw (blocked site data, some private windows). The app
// then still works; the sign-in just doesn't survive a reload.
function readStored(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStored(credential, kind) {
  try {
    localStorage.setItem(STORAGE_KEY, credential);
    if (kind) localStorage.setItem(KIND_KEY, kind);
    else localStorage.removeItem(KIND_KEY);
    localStorage.removeItem(OLD_ADMIN_FLAG);
  } catch {
    // see readStored
  }
}

// Removes the stored credential only if it is still the one named: another tab
// may have signed in since, and its sign-in must survive this tab's sign-out.
function dropStored(credential) {
  try {
    if (localStorage.getItem(STORAGE_KEY) !== credential) return;
    localStorage.removeItem(STORAGE_KEY);
    localStorage.removeItem(KIND_KEY);
    localStorage.removeItem(OLD_ADMIN_FLAG);
  } catch {
    // see readStored
  }
}

const storedKind = () => readStored(KIND_KEY) || (readStored(OLD_ADMIN_FLAG) ? "admin" : null);

// Whose a kept edit is: accountKey, except that the admin token has its own key.
const ownerKey = (who, kind) =>
  who?.role === "admin" && kind === "admin_token" ? TOKEN_ADMIN_KEY : accountKey(who);

// Whether an edit kept for `owner` belongs to the account `key` too. The
// server's admin token and an admin username are one account to the server, with
// the same runs, and the sign-in screen offers either: a kept edit survives
// switching between them. Otherwise the keys must match.
const sameOwner = (owner, key) =>
  owner === key ||
  (String(owner).startsWith("admin:") && String(key).startsWith("admin:") &&
    (owner === TOKEN_ADMIN_KEY || key === TOKEN_ADMIN_KEY));

// Which sign-in form and sentence fit a credential that stopped working.
const endedKind = (who, kind) =>
  who?.role === "admin" || kind === "admin" || kind === "admin_token"
    ? "admin"
    : kind === "user"
      ? "user"
      : "token";

// Turn a failed boot probe into something a human can act on. A bare
// "404 Not Found" tells the user nothing about what is actually wrong.
function describe(err) {
  if (err.status === 0)
    return { status: 0, message: "Cannot reach the backend. Is the bridge running on :8000?" };
  if (err.status === 404)
    return {
      status: 404,
      message:
        "This backend has no auth endpoints — /api/auth/me returned 404. " +
        "The server-side auth work is not deployed yet.",
    };
  return { status: err.status, message: err.message };
}

export function AuthProvider({ children }) {
  const [identity, setIdentity] = useState(null);
  // "checking" until the boot probe resolves — otherwise a refresh would flash
  // the login screen before /auth/me comes back.
  const [ready, setReady] = useState(false);
  const [bootError, setBootError] = useState(null);
  // Why the sign-in screen is showing, when it isn't a deliberate sign-out:
  // {reason: "ended" | "password" | "elsewhere", kind: "user" | "admin" | "token", detail}.
  const [ended, setEnded] = useState(null);
  // The CV edits that were on screen, unsaved, when a sign-in ended under them,
  // as {texts, owner}. In memory only — never in browser storage. The text is
  // handed out only while signed in (salvagedEdits, below), so nobody reads it
  // off the sign-in screen; it lasts until dismissed, a deliberate sign-out, or
  // a sign-in by a different account.
  const [salvaged, setSalvaged] = useState(null);
  // What this tab is signed in with. Refs, written only by apply() and
  // refresh(): endSession is registered once (below), and a 401 or a late reply
  // can arrive before React re-renders.
  const credentialRef = useRef(null);
  const kindRef = useRef(null);
  const identityRef = useRef(null);
  const bootingRef = useRef(true); // check() is deciding who this tab is
  // The credential whose account this tab is deleting. The server ends it before
  // it answers, so a 401 meanwhile must not read as "your session ended".
  const deletingRef = useRef(null);
  // {credential, until}: a delete that got no clear answer. The server may still
  // finish it, so a sign-out soon after is not "your session ended".
  const unsureRef = useRef(null);

  // The one place the signed-in credential changes. `persist` is false when the
  // browser's stored sign-in moved on while this one was being checked.
  const apply = (credential, who, kind = null, persist = true) => {
    if (!credential && credentialRef.current) dropStored(credentialRef.current);
    // An admin who didn't come through the password form used the admin token.
    const known = who?.role === "admin" && kind !== "admin" ? "admin_token" : kind;
    credentialRef.current = credential || null;
    kindRef.current = credential ? known : null;
    identityRef.current = who;
    setToken(credential);
    if (credential && persist) writeStored(credential, known);
    setIdentity(who);
  };

  // Probe /auth/me on boot whether or not a credential is stored. With none a
  // live backend answers 401 (→ login screen); a backend without the auth
  // routes answers 404 (→ boot error). That difference is the whole point:
  // without it, a missing backend is indistinguishable from being logged out.
  // Only a 401 discards a stored credential: a server that is down proves
  // nothing about it.
  const check = useCallback(async () => {
    bootingRef.current = true;
    let answered = false;
    setBootError(null);
    setReady(false);
    const stored = readStored(STORAGE_KEY);
    const kind = stored ? storedKind() : null;
    setToken(stored);
    try {
      const who = await get("/auth/me");
      // Another tab may have signed out or in meanwhile: don't write over it.
      apply(stored, who, kind, readStored(STORAGE_KEY) === stored);
      answered = true;
    } catch (err) {
      if (err.status === 401) {
        answered = true;
        if (stored) {
          // It stopped working while the page was closed: say so, on its form.
          dropStored(stored);
          setEnded({ reason: "ended", kind: endedKind(null, kind), detail: null });
        }
        apply(null, null);
      } else setBootError(describe(err));
    } finally {
      bootingRef.current = false;
      setReady(true);
    }
    // Storage may have changed while we asked; the listener sat that out.
    if (answered) follow();
  }, []);

  useEffect(() => {
    check();
  }, [check]);

  // A reload or a closed tab would drop a kept edit: ask first. Held here, not in
  // SalvagedEdit, which is not on the sign-in screen. Not useUnsavedEdit: that
  // would also trip "log out", "new run" and Resume, which are about other edits.
  const keeping = salvaged !== null;
  useEffect(() => {
    if (!keeping) return;
    const warn = (e) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [keeping]);

  // An unsaved edit of the CV (the final review's editor, or one kept after a
  // run ended) dies with the screen that holds it: read it out before the app
  // unmounts. Not used by logout(): that one asks first (Header's LogoutItem).
  const keepUnsavedEdit = (who) => {
    const texts = unsavedEditTexts();
    // No identity: a 401 signed out first and has kept these already, under
    // their owner. Keeping them again with none would drop them at sign-in.
    if (!texts.length || !who) return;
    const owner = ownerKey(who, kindRef.current);
    // Later ones are added, not written over earlier ones. Separate entries, so
    // each can be copied alone; the same text twice is kept once.
    setSalvaged((s) => {
      const earlier = s && sameOwner(s.owner, owner) ? s.texts : [];
      return { texts: [...new Set([...earlier, ...texts])], owner };
    });
  };

  // The credential stopped working mid-session: sign out, and tell LoginScreen
  // why. `detail` is the server's sentence when there is one.
  const endSession = (detail) => {
    if (!credentialRef.current) return; // already signed out
    leave("ended", detail);
  };

  // Sign this tab out without having been asked to here.
  const leave = (reason, detail) => {
    // deleteAccount's own answer decides what happened.
    if (deletingRef.current && deletingRef.current === credentialRef.current) return;
    const who = identityRef.current;
    const unsure = unsureRef.current;
    // Not for a sign-in as someone else: that says nothing about this account.
    if (unsure && detail !== SIGNED_IN_ELSEWHERE && unsure.credential === credentialRef.current && Date.now() < unsure.until) {
      setSalvaged(null); // nothing is kept for an account that is probably gone
      setEnded({ reason: "unconfirmed", kind: endedKind(who, kindRef.current), detail: null });
      apply(null, null);
      return;
    }
    keepUnsavedEdit(who);
    keepLostNames(); // new tokens on screen go with the console: remember whose
    // A sign-out chosen in another tab: tidy up as one chosen here would. Best
    // effort, as that tab may have ended this credential already.
    if (reason === "elsewhere") runSignOutHooks(credentialRef.current);
    setEnded({
      reason,
      kind: endedKind(who, kindRef.current),
      detail: typeof detail === "string" ? detail : null,
    });
    apply(null, null); // never removes a stored sign-in that isn't this tab's
  };

  // Every sign-in ends here, whichever form it came from. A kept edit stays only
  // for the account it came from: the next person at this screen must not be
  // shown someone else's CV.
  const signedIn = (credential, who, kind, persist = true) => {
    apply(credential, who, kind, persist);
    unsureRef.current = null;
    setEnded(null);
    const key = ownerKey(who, kindRef.current);
    setSalvaged((s) => (s && s.owner != null && sameOwner(s.owner, key) ? s : null));
  };

  // Another tab changed the stored sign-in. Never through check(): that blanks
  // the app, taking an open review and its stream with it. A tab that is signed
  // in is never switched to a different account under the person using it: it
  // signs out and says why. This writes nothing to storage.
  const follow = async () => {
    if (bootingRef.current) return;
    const stored = readStored(STORAGE_KEY);
    const mine = credentialRef.current;
    if (stored === mine) return;
    if (!stored) {
      if (mine) leave("elsewhere", SIGNED_OUT_ELSEWHERE);
      return;
    }
    let who;
    try {
      who = await get("/auth/me", stored);
    } catch {
      return; // not usable, or can't be asked: this tab stays as it is
    }
    // Changed again while asking: the later event deals with that.
    if (readStored(STORAGE_KEY) !== stored || credentialRef.current !== mine) return;
    const kind = storedKind();
    if (!mine) signedIn(stored, who, kind, false);
    else if (accountKey(who) === accountKey(identityRef.current)) apply(stored, who, kind, false);
    else leave("elsewhere", SIGNED_IN_ELSEWHERE);
  };

  useEffect(() => {
    const onStorage = (e) => {
      // key is null when all of storage was cleared.
      if (e.key === STORAGE_KEY || e.key === null) follow();
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);

  // A credential revoked while the app is open makes the next call 401. Handle it
  // once here rather than at every call site.
  useEffect(() => {
    setUnauthorizedHandler(endSession);
    return () => setUnauthorizedHandler(null);
  }, []);

  // A pasted access token. It travels in the body only: as a header, a stray
  // character in a paste would fail before the request left, and read as
  // "cannot reach the backend".
  const login = async (token) => {
    const who = await post("/auth/login", { token });
    signedIn(token, who, null);
    return who;
  };

  // Name and password. The reply carries the identity in the /auth/me shape, so
  // no second request is needed.
  const userLogin = async (identifier, password) => {
    const { session, identity: who } = await post("/user/login", { identifier, password });
    signedIn(session, who, "user");
    return who;
  };

  // Admin password sign-in (B4). The session id is used exactly like a token:
  // stored under the same key, sent as a bearer. The reply carries the identity,
  // as the user one does, so a second request can't fail and strand the session.
  const adminLogin = async (username, password) => {
    const { session, identity: who } = await post("/admin/login", { username, password });
    signedIn(session, who, "admin");
    return who;
  };

  // Ask for a password account. Never signs in: an admin approves it first.
  const register = (identifier, password, note) =>
    post("/user/register", { identifier, password, note });

  // A deliberate sign-out. The page clears at once and doesn't wait for the
  // server. The sign-out hooks get the credential first; the logout follows when
  // they have settled, carrying the credential it is ending, so it can't
  // overtake their requests. A password session the server never
  // hears about expires by itself. Both logout routes answer 200 and do nothing
  // for a pasted token or the server's admin token, so the role alone picks one.
  const logout = () => {
    const mine = credentialRef.current;
    const admin = identityRef.current?.role === "admin";
    const cleaned = runSignOutHooks(mine);
    setSalvaged(null);
    setEnded(null);
    apply(null, null);
    if (!mine) return;
    cleaned
      .then(() => (admin ? post("/admin/logout", undefined, mine) : post("/user/logout", undefined, mine)))
      .catch(() => {});
  };

  // More runs on the account you're signed in as. The server takes the account
  // from the bearer credential, never from a name.
  const requestMore = (note) => post("/auth/request-more", { note });

  // Re-read the identity so the runs-remaining counter stays honest after a run
  // consumes one. /auth/me is exempt from the central 401 handler (it's also the
  // boot probe, in check()), so a 401 here ends the session itself. Anything
  // else (unreachable, 5xx) leaves it alone. A reply that lands after the
  // credential changed is ignored: it would put a signed-out account back.
  const refresh = (reason) => {
    const mine = credentialRef.current;
    if (!mine) return Promise.resolve();
    return get("/auth/me")
      .then((who) => {
        if (credentialRef.current !== mine) return;
        identityRef.current = who;
        setIdentity(who);
        unsureRef.current = null; // the account is still there
      })
      .catch((err) => {
        if (err.status === 401 && credentialRef.current === mine) endSession(reason);
      });
  };

  // The signed-in password account changes its password. The server then ends
  // every session of the account, this one included (`reauth_required`).
  const changePassword = async (current, next) => {
    const mine = credentialRef.current;
    const admin = identityRef.current?.role === "admin";
    let res;
    try {
      res = admin
        ? await post("/admin/password", { current, new: next })
        : await post("/user/password", { current, new: next });
    } catch (err) {
      // Too many wrong current passwords ends the session but answers 400, so
      // ask who we still are; a 401 there signs out with the server's sentence.
      if (err.status === 400 && credentialRef.current === mine) await refresh(err.detail);
      throw err;
    }
    // A 401 elsewhere may have signed us out first; the notice is still this one.
    if (res?.reauth_required && (!credentialRef.current || credentialRef.current === mine)) {
      keepUnsavedEdit(identityRef.current);
      keepLostNames(); // changed knowingly with a token still shown: say which
      setEnded({ reason: "password", kind: admin ? "admin" : "user", detail: null });
      apply(null, null);
    }
    return res;
  };

  // Delete the signed-in user's account. body: {password} for a password
  // session, {token} for a token sign-in. Nothing typed here is kept: no CV edit,
  // no salvaged text.
  const deleteAccount = async (body) => {
    const mine = credentialRef.current;
    const form = endedKind(identityRef.current, kindRef.current); // logout() would clear it
    deletingRef.current = mine;
    try {
      await post("/me/delete", body);
    } catch (err) {
      deletingRef.current = null;
      // 401: signed out for another reason (a 4th wrong password, an ended session).
      if (err.status === 401) {
        endSession(err.detail);
        throw err;
      }
      // 503 is the server saying it is not done. Anything else without a clear
      // answer may have worked: a dead credential now means it did.
      const unsure = !err.status || (err.status >= 500 && err.status !== 503);
      let gone = false;
      if (unsure) {
        gone = await get("/auth/me", mine).then(() => false, (e) => e.status === 401);
        err.unsure = true;
        if (!gone) unsureRef.current = { credential: mine, until: Date.now() + 5 * 60 * 1000 };
      }
      if (!gone) {
        // Signed out meanwhile: the Account page that would show the error is gone.
        // A clear refusal (400, 429) deleted nothing: their sign-out stands as is.
        if (!credentialRef.current && (err.unsure || err.status === 503)) {
          setEnded({ reason: "unconfirmed", kind: form, detail: null });
          post("/user/logout", undefined, mine).catch(() => {}); // refused while closing
          throw err;
        }
        // The 3rd wrong password ends the session but answers 400; and a sign-out
        // from another tab was held back above.
        if (credentialRef.current === mine) await refresh(err.detail);
        follow();
        throw err;
      }
    } finally {
      deletingRef.current = null;
    }
    if (credentialRef.current && credentialRef.current !== mine) return;
    setSalvaged(null);
    setEnded({ reason: "deleted", kind: "user", detail: null });
    if (credentialRef.current) apply(null, null);
    else dropStored(mine);
  };

  return (
    <AuthContext.Provider
      value={{
        identity,
        ready,
        bootError,
        ended,
        // The text only for a signed-in page (signedIn has already dropped
        // another account's); the sign-in screen learns no more than that one
        // is kept.
        salvagedEdits: identity ? salvaged?.texts ?? null : null,
        hasSalvagedEdit: keeping,
        dismissSalvagedEdit: () => setSalvaged(null),
        login,
        userLogin,
        adminLogin,
        register,
        logout,
        changePassword,
        deleteAccount,
        requestMore,
        refresh,
        retry: check,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}
