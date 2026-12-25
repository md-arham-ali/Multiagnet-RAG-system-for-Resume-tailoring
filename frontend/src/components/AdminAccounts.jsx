import React, { useState } from "react";
import { get, post, queryString } from "../api.js";
import { usePaged } from "../usePaged.js";
import {
  CARD, ROW, NEUTRAL, GREEN, DANGER, INPUT, when, errorText, unsettled,
  Tag, Confirm, Note, ErrorLine, ListFooter,
} from "./adminUi.jsx";
import {
  runsProblem, runsLeftText, runsUsedText, grantConfirm, issueForConfirm, grantedRuns, topupStillOpen,
  waitingRequests, SEVERAL_LIVE, NO_LIVE_TOKEN, HAS_PASSWORD_TAG, GRANT_NO_REPLY, ACCOUNT_ISSUE_NO_REPLY,
  adminDeleteConfirm, adminDeleted, ADMIN_DELETE_GONE, ADMIN_DELETE_NO_REPLY,
} from "../copy.js";

// Read-only account list, plus the two things that can be done to one: add runs
// to its live token, or give it a token when it has none. Both by profile_id,
// never by name.
// The server's own admin account (auth/store.py), which it refuses to delete.
const ADMIN_ACCOUNT = "p-__admin__";
export default function AdminAccounts({ active, onSecret, onChanged, onAudit, onDeleted, maxGrant }) {
  const [typed, setTyped] = useState("");
  const [q, setQ] = useState("");
  const [open, setOpen] = useState(null); // {id, action: "grant" | "issue" | "delete"}
  const [typedName, setTypedName] = useState("");
  const [runs, setRuns] = useState("2");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [problem, setProblem] = useState(null); // the runs box of the open row
  const [note, setNote] = useState(null);

  const list = usePaged(
    (cursor, limit) => {
      const query = queryString({ q, cursor, limit });
      return get(`/admin/accounts${query}`).then((r) => ({ rows: r.accounts || [], total: r.total, next: r.next_cursor }));
    },
    q,
    active
  );

  const start = (id, action) => {
    setOpen({ id, action });
    setRuns("2");
    setTypedName("");
    setError(null);
    setProblem(null);
    setNote(null);
  };

  const apply = async (account) => {
    const wrong = runsProblem(runs, maxGrant);
    setProblem(wrong);
    if (wrong) return;
    const { profile_id: id, display, pending_requests: waiting } = account;
    const action = open.action;
    setBusy(true);
    setError(null);
    try {
      if (action === "grant") {
        const res = await post(`/admin/accounts/${encodeURIComponent(id)}/grant-runs`, { runs: Number(runs) });
        // Granting answers no request: approving one later adds more again.
        setNote(`${grantedRuns(display || id, res.runs_remaining)}${waiting > 0 ? ` ${topupStillOpen(waiting)}` : ""}`);
      } else {
        const res = await post("/admin/tokens", { profile_id: id, runs: Number(runs) });
        onSecret({ tokenId: res.token_id, token: res.token, identifier: res.identifier, profileId: id });
      }
      setOpen(null);
    } catch (err) {
      // A grant that got no answer may have been applied: say so, don't retry.
      setError(unsettled(err) ? (action === "grant" ? GRANT_NO_REPLY : ACCOUNT_ISSUE_NO_REPLY) : errorText(err));
      setOpen(null);
    } finally {
      setBusy(false);
      list.reload();
      onChanged();
    }
  };

  // Permanent. The admin types the name; the server checks it again.
  const remove = async (account) => {
    const { profile_id: id, display } = account;
    const name = display || id;
    setBusy(true);
    setError(null);
    let ended = true; // false: the server refused, so the form stays
    try {
      await post(`/admin/accounts/${encodeURIComponent(id)}/delete`, { confirm: typedName });
      setNote(adminDeleted(name));
      onDeleted({ id, display });
    } catch (err) {
      if (err.status === 404) {
        setError(ADMIN_DELETE_GONE);
        onDeleted({ id, display });
      } else if (unsettled(err)) {
        setError(ADMIN_DELETE_NO_REPLY);
        onDeleted({ id, display, unsure: true });
      } else {
        setError(errorText(err));
        ended = false;
      }
    } finally {
      if (ended) setOpen(null);
      setBusy(false);
      list.reload();
      onChanged();
    }
  };

  const search = (e) => {
    e.preventDefault();
    setQ(typed.trim());
  };

  return (
    <div className="space-y-3">
      <form onSubmit={search} className="flex flex-wrap items-center gap-2">
        <input value={typed} onChange={(e) => setTyped(e.target.value)} placeholder="name or account id" aria-label="search accounts" className={`${INPUT} flex-1 min-w-[10rem]`} />
        <button type="submit" className={NEUTRAL}>Search</button>
        {q && (
          <button type="button" onClick={() => { setTyped(""); setQ(""); }} className={NEUTRAL}>Clear</button>
        )}
      </form>

      {note && <Note onClose={() => setNote(null)}>{note}</Note>}
      <ErrorLine>{error}</ErrorLine>

      <div className={CARD}>
        {list.total != null && (
          <div className="px-3 py-2 text-[11px] text-[#5c5f66] border-b border-[#26282e]">
            {list.total} account{list.total === 1 ? "" : "s"}
          </div>
        )}
        {(list.rows || []).map((a) => {
          const name = a.display || a.profile_id;
          const here = open?.id === a.profile_id;
          return (
            <div key={a.profile_id} className={ROW}>
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                  <span className="flex flex-wrap items-center gap-2">
                    <span className="text-[13px] text-[#d7d9de] break-all">{name}</span>
                    {a.has_password && <Tag>{HAS_PASSWORD_TAG}</Tag>}
                    {a.pending_requests > 0 && (
                      <Tag tone="text-[#e8b44c] border-[#e8b44c]/40">{waitingRequests(a.pending_requests)}</Tag>
                    )}
                  </span>
                  <div className="text-[11px] text-[#85888f] mt-0.5 break-words">
                    {a.live_token_id
                      ? [runsLeftText(a.runs_remaining), runsUsedText(a.runs_allowed, a.runs_remaining)].filter(Boolean).join(" · ")
                      : NO_LIVE_TOKEN} · {a.tokens_live} live of {a.tokens_total} token
                    {a.tokens_total === 1 ? "" : "s"} · since {when(a.created)}
                  </div>
                  {a.tokens_live > 1 && <div className="text-[12px] text-[#e8b44c] mt-0.5">{SEVERAL_LIVE}</div>}
                </div>
                {!here && (
                  <div className="flex gap-2 shrink-0">
                    <button type="button" onClick={() => onAudit(a.profile_id)} className={NEUTRAL}>Log</button>
                    {a.profile_id !== ADMIN_ACCOUNT && (
                      <button type="button" disabled={busy} onClick={() => start(a.profile_id, "delete")} className={DANGER}>
                        Delete
                      </button>
                    )}
                    {a.live_token_id ? (
                      <button type="button" disabled={busy || a.tokens_live > 1} onClick={() => start(a.profile_id, "grant")} className={GREEN}>
                        Add runs
                      </button>
                    ) : (
                      <button type="button" disabled={busy} onClick={() => start(a.profile_id, "issue")} className={GREEN}>
                        Issue token
                      </button>
                    )}
                  </div>
                )}
              </div>
              {here && open.action === "delete" && (
                <div>
                  <Confirm
                    text={adminDeleteConfirm(name)}
                    yes="Delete for good"
                    busy={busy}
                    yesDisabled={!typedName.trim()}
                    onYes={() => remove(a)}
                    onNo={() => setOpen(null)}
                  />
                  <input value={typedName} onChange={(e) => setTypedName(e.target.value)} placeholder={name} aria-label="account name" autoComplete="off" className={`${INPUT} w-full mt-1.5`} />
                </div>
              )}
              {here && open.action !== "delete" && (
                <div>
                  <div className="flex items-center gap-2 mt-1.5">
                    <span className="text-[12px] text-[#85888f]">runs</span>
                    <input type="number" min={1} max={maxGrant} value={runs} onChange={(e) => setRuns(e.target.value)} aria-label="runs" className={`${INPUT} w-20`} />
                  </div>
                  <ErrorLine>{problem}</ErrorLine>
                  <Confirm
                    text={
                      open.action === "grant"
                        ? grantConfirm(name, runs)
                        : issueForConfirm(name, a.has_password, a.pending_requests)
                    }
                    yes={open.action === "grant" ? "Add runs" : "Issue token"}
                    busy={busy}
                    onYes={() => apply(a)}
                    onNo={() => setOpen(null)}
                  />
                </div>
              )}
            </div>
          );
        })}
        <ListFooter list={list} empty="no accounts match" />
      </div>
    </div>
  );
}
