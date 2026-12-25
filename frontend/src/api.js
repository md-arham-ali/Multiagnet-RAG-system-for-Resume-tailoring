// All backend access goes through these helpers. Same-origin /api is
// proxied to the bridge (scripts/frontend_api.py) by nginx (Docker) or Vite (dev).

// Carries the HTTP status so callers can tell 401 (log back in) from 403
// (no runs left / not yours) from 404 (route not deployed). Status 0 is
// reserved for "the request never reached a server at all".
export class ApiError extends Error {
  constructor(status, text) {
    super(status === 0 ? text : `${status} ${text}`);
    this.status = status;
    // The server's own reason without the status prefix, for callers that put
    // it inside a sentence of their own.
    this.detail = text;
  }
}

// The bearer credential (a pasted access token, or a password session), held in
// module scope and set by AuthContext on boot and on sign-in/out. Every request
// below attaches it when present.
let token = null;
let onUnauthorized = null;

export function setToken(value) {
  token = value || null;
}

// Called on a 401 so a credential revoked mid-session signs out once, centrally,
// instead of every call site having to notice. See AuthContext.
export function setUnauthorizedHandler(fn) {
  onUnauthorized = fn;
}

// A 401 ends the session only if it answers the credential the page holds now.
// A reply that arrives after a sign-out, or for whoever was signed in before,
// says nothing about the current session; neither does a request sent with no
// credential. `sent` is the credential the failed request carried.
function refused(sent) {
  if (onUnauthorized && sent && sent === token) onUnauthorized();
}

// These legitimately 401 while signing in or probing on boot — firing the global
// handler there would tear down a session that was never established. The two
// password logins answer 401 for a wrong password; that must not sign out
// whoever is already signed in (B5 spec §13.18).
const NO_GLOBAL_401 = new Set(["/auth/login", "/auth/me", "/user/login", "/admin/login"]);

// FastAPI answers an error with {"detail": "..."} — or, for a validation
// failure, {"detail": [{"msg": ..., "loc": [...]}, ...]}. Without this the raw
// body became the message and the user read
// `422 {"detail":[{"type":"string_too_long",...}]}` off the screen.
function readDetail(text) {
  try {
    const detail = JSON.parse(text)?.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail) && detail.length) {
      const first = detail[0];
      // loc is ["body", "job_description"] — the field name is the useful half.
      const field = Array.isArray(first?.loc) ? first.loc[first.loc.length - 1] : null;
      const msg = first?.msg || "is not valid";
      return field ? `${field}: ${msg}` : msg;
    }
  } catch {
    // not JSON (an nginx page, an empty body) — fall through to the raw text
  }
  // A proxy's own HTML error page (nginx's 504 or 413) has nothing worth showing.
  return /^\s*</.test(text) ? "the server answered with an error page and no details" : text;
}

const UNREACHABLE = "cannot reach the backend";

function isJson(text) {
  try {
    JSON.parse(text);
    return true;
  } catch {
    return false;
  }
}

// The error for a non-2xx answer. A 502 that isn't FastAPI's JSON comes from the
// proxy in front of it (nginx): the backend is
// down or restarting, so the request never reached it. That is the same failure
// as a refused connection, so it becomes status 0 and every caller's "can't
// reach the server" wording applies, instead of nginx's HTML page on screen.
function failure(status, text) {
  if (status === 502 && !isJson(text)) return new ApiError(0, UNREACHABLE);
  const err = new ApiError(status, readDetail(text));
  // A 429 carries {"detail", "retry_after": seconds} (the header is not readable
  // here); keep the number so a screen can say how long to wait.
  if (status === 429) {
    try {
      const wait = JSON.parse(text)?.retry_after;
      if (Number.isFinite(wait)) err.retryAfter = wait;
    } catch {
      // not JSON: no number
    }
  }
  return err;
}

// `as` sends another credential than the page's current one. A 401 on such a
// request never signs anyone out (refused() checks it against the current one).
async function request(method, path, body, as) {
  const sent = as ?? token;
  let res;
  try {
    res = await fetch(`/api${path}`, {
      method,
      headers: {
        ...(body === undefined ? {} : { "content-type": "application/json" }),
        ...(sent ? { authorization: `Bearer ${sent}` } : {}),
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  } catch {
    // Network-level failure: no response, so no status. Normalise it to an
    // ApiError too, otherwise callers get a bare TypeError with no .status
    // and cannot tell "backend down" from "backend said no".
    throw new ApiError(0, UNREACHABLE);
  }
  if (!res.ok) {
    const err = failure(res.status, await res.text());
    if (res.status === 401 && !NO_GLOBAL_401.has(path.split("?")[0])) refused(sent);
    throw err;
  }
  if (res.status === 204) return null; // DELETE answers with no body
  return res.json();
}

// Upload one file as multipart form data, field `file`. XMLHttpRequest rather
// than fetch because fetch cannot report upload progress. No content-type
// header: the browser has to add the multipart boundary itself.
export function upload(path, file, onProgress) {
  return new Promise((resolve, reject) => {
    const sent = token;
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api${path}`);
    if (sent) xhr.setRequestHeader("authorization", `Bearer ${sent}`);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) onProgress(e.loaded / e.total);
    };
    xhr.onerror = () => reject(new ApiError(0, UNREACHABLE));
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          resolve(xhr.responseText ? JSON.parse(xhr.responseText) : null);
        } catch {
          reject(new ApiError(xhr.status, "the server's reply could not be read"));
        }
        return;
      }
      if (xhr.status === 401) refused(sent);
      reject(failure(xhr.status, xhr.responseText));
    };
    const form = new FormData();
    form.append("file", file);
    xhr.send(form);
  });
}

// Save a file the API serves. A plain <a href> cannot carry the bearer token,
// so fetch the bytes with it and hand them to the browser as a download.
export async function download(path, filename) {
  const sent = token;
  let res;
  try {
    res = await fetch(`/api${path}`, { headers: sent ? { authorization: `Bearer ${sent}` } : {} });
  } catch {
    throw new ApiError(0, UNREACHABLE);
  }
  if (!res.ok) {
    const err = failure(res.status, await res.text());
    if (res.status === 401) refused(sent);
    throw err;
  }
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

// "?a=1&b=2" from the values that are set. An empty value is never sent: the
// server reads it as a filter that matches nothing, or refuses it. Every value
// is encoded (a log cursor holds "+" and "|").
export function queryString(params) {
  const parts = Object.entries(params)
    .filter(([, value]) => value !== null && value !== undefined && value !== "")
    .map(([key, value]) => `${key}=${encodeURIComponent(value)}`);
  return parts.length ? `?${parts.join("&")}` : "";
}

export const get = (path, as) => request("GET", path, undefined, as);
export const post = (path, body, as) => request("POST", path, body ?? {}, as);
export const put = (path, body) => request("PUT", path, body ?? {});
export const del = (path, as) => request("DELETE", path, undefined, as);

// Live run events (server-sent). Returns a close() function straight away.
// EventSource cannot set headers, and a credential in the URL is written to
// access logs (DEC-226 stops nginx logging it; uvicorn still would), so the page
// first asks for a ticket: POST /runs/{id}/stream-ticket, bearer-authenticated,
// answers {ticket, expires_in: 60}. The ticket is single-use, bound to this run
// and this credential, and is what rides in the URL (`?ticket=`). Every open
// mints a fresh one — EventSource is closed on its first error below, never left
// to auto-reconnect, because that retry would resend a ticket already spent.
// If the ticket can't be had, the stream is simply "ended" (onEnd), as when the
// connection drops: there is deliberately no fallback to `?token=`, which would
// put the credential back in the URL. A 401 here also ends the session, through
// request(). Backend half DEC-242, this half DEC-250. onEnd gets the ticket
// request's ApiError when that is why the stream never opened (a 429 carries
// `retryAfter`, so the page can say to wait); a dropped stream passes nothing.
export function openEvents(runId, onEvent, onEnd) {
  let closed = false;
  let source = null;
  post(`/runs/${encodeURIComponent(runId)}/stream-ticket`)
    .then(({ ticket }) => {
      if (closed) return;
      source = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events?ticket=${encodeURIComponent(ticket)}`);
      source.onmessage = (msg) => onEvent(JSON.parse(msg.data));
      source.onerror = () => {
        source.close();
        if (!closed && onEnd) onEnd();
      };
    })
    .catch((err) => {
      if (!closed && onEnd) onEnd(err);
    });
  return () => {
    closed = true;
    if (source) source.close();
  };
}
