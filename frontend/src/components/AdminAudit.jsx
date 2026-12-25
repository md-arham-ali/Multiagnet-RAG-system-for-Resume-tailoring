import React, { useState } from "react";
import { get, queryString } from "../api.js";
import { usePaged } from "../usePaged.js";
import { CARD, ROW, NEUTRAL, INPUT, ListFooter } from "./adminUi.jsx";
import { AUDIT_HELP, AUDIT_RUNS_HELP } from "../copy.js";

// "admin" also matches every named admin line (backend/logplane.py query).
const ACTORS = [["", "anyone"], ["admin", "admins"], ["cli", "command line"], ["account", "users"], ["anonymous", "not signed in"]];
// Suggestions only: the server has no list of event names, so any can be typed.
const EVENTS = [
  "login_ok", "login_failed", "user_login_ok", "user_login_failed", "admin_login_ok", "admin_login_failed",
  "account_registered", "request_more", "request_approved", "request_rejected", "token_issued",
  "token_reissued", "token_revoked", "runs_granted", "user_password_changed", "admin_password_changed",
  "forbidden", "throttled",
  "run_stop_requested", "run_resumed", "profile_entry_deleted", "document_downloaded", "document_deleted",
  "account_exported", "cv_deleted", "admin_data_access", "request_access", "user_logout", "user_password_set",
  "user_session_locked", "user_sessions_ended", "user_state_saved", "admin_logout", "admin_session_locked",
  "admin_created", "admin_sessions_ended", "account_delete_started", "account_deleted", "review_answered",
];
// The two logs this screen reads. A failed run's raw error (`error_detail`, admin
// only) is in the run log, not the audit log; its only event of interest is
// run_error, so that view fixes the event.
const LOGS = [["audit", "audit log"], ["run", "failed runs"]];

const value = (v) => (v !== null && typeof v === "object" ? JSON.stringify(v) : String(v));
// Fields are shown as text, whatever they hold.
const fieldsText = (fields) =>
  Object.entries(fields || {}).map(([k, v]) => `${k}=${value(v)}`).join("  ");

// The audit log, newest first. `target` ({profileId, n}) is set by the other
// tabs' "Log" buttons.
export default function AdminAudit({ active, target }) {
  const [actor, setActor] = useState("");
  const [log, setLog] = useState("audit");
  const [typed, setTyped] = useState({ event: "", account: "" });
  const [applied, setApplied] = useState({ event: "", account: "" });

  // Taken during render, not in an effect: an effect runs after the list has
  // already asked with the old filters, and the server records that read of
  // another account's lines (DEC-400).
  const [handled, setHandled] = useState(null);
  if (target && target.n !== handled) {
    const next = { event: "", account: target.profileId };
    setHandled(target.n);
    setActor("");
    setLog("audit");
    setTyped(next);
    setApplied(next);
  }

  const list = usePaged(
    (cursor, limit) => {
      // kind is always set: without it five logs are merged and run steps drown this one.
      const failed = log === "run";
      const query = queryString({
        kind: log, actor: failed ? "" : actor, event: failed ? "run_error" : applied.event,
        profile_id: applied.account, limit, cursor,
      });
      return get(`/admin/logs${query}`).then((r) => ({ rows: r.entries || [], next: r.next_cursor }));
    },
    `${log}|${actor}|${applied.event}|${applied.account}`,
    active
  );

  const submit = (e) => {
    e.preventDefault();
    setApplied({ event: typed.event.trim(), account: typed.account.trim() });
  };

  return (
    <div className="space-y-3">
      <form onSubmit={submit} className="flex flex-wrap items-center gap-2">
        <select value={log} onChange={(e) => setLog(e.target.value)} aria-label="log" className={INPUT}>
          {LOGS.map(([v, label]) => (
            <option key={v} value={v}>{label}</option>
          ))}
        </select>
        {log === "audit" && (
          <select value={actor} onChange={(e) => setActor(e.target.value)} aria-label="who" className={INPUT}>
            {ACTORS.map(([v, label]) => (
              <option key={label} value={v}>{label}</option>
            ))}
          </select>
        )}
        {log === "audit" && (
          <input value={typed.event} onChange={(e) => setTyped({ ...typed, event: e.target.value })} placeholder="event" aria-label="event" list="audit-events" className={`${INPUT} w-44`} />
        )}
        <datalist id="audit-events">
          {EVENTS.map((name) => (
            <option key={name} value={name} />
          ))}
        </datalist>
        <input value={typed.account} onChange={(e) => setTyped({ ...typed, account: e.target.value })} placeholder="account id" aria-label="account id" className={`${INPUT} w-44`} />
        <button type="submit" className={NEUTRAL}>Apply</button>
        <button type="button" onClick={list.reload} className={NEUTRAL}>Refresh</button>
      </form>
      <div className="text-[11px] text-[#5c5f66]">{log === "run" ? AUDIT_RUNS_HELP : AUDIT_HELP}</div>

      <div className={CARD}>
        {(list.rows || []).map((entry, i) => (
          <div key={`${entry.ts}-${i}`} className={ROW}>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[12px]">
              <span className="text-[#5c5f66]">{entry.ts?.slice(0, 19).replace("T", " ")}</span>
              <span className="text-[#d7d9de]">{entry.event}</span>
              <span className="text-[#85888f] break-all">{entry.actor}</span>
              {entry.profile_id && <span className="text-[#5c5f66] break-all">{entry.profile_id}</span>}
              {entry.run_id && <span className="text-[#5c5f66]">run {entry.run_id}</span>}
            </div>
            {fieldsText(entry.fields) && (
              <div className="text-[11px] text-[#85888f] mt-0.5 break-all whitespace-pre-wrap">{fieldsText(entry.fields)}</div>
            )}
          </div>
        ))}
        <ListFooter list={list} empty="no entries match" />
      </div>
    </div>
  );
}
