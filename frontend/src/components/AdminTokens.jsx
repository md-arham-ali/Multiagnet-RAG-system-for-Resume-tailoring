import React, { useEffect, useState } from "react";
import { get, post, queryString } from "../api.js";
import { usePaged } from "../usePaged.js";
import {
  CARD, ROW, NEUTRAL, GREEN, DANGER, INPUT, when, errorText, unsettled,
  Tag, Confirm, Note, ErrorLine, ListFooter,
} from "./adminUi.jsx";
import {
  runsProblem, runsLeftText, runsUsedText, revokeConfirm, reissueConfirm, revokedToken, PASSWORD_ENDED,
  REISSUE_PASSWORD_GONE, ISSUE_NO_REPLY, REISSUE_NO_REPLY, REVOKE_NO_REPLY, ISSUE_HELP,
} from "../copy.js";

// The filter values are the server's row statuses ("used-up" with a hyphen).
const STATUSES = [["", "all"], ["active", "active"], ["used-up", "used up"], ["revoked", "revoked"], ["expired", "expired"]];
const TONE = {
  active: "text-[#4ade80] border-[#4ade80]/40",
  "used-up": "text-[#e8b44c] border-[#e8b44c]/40",
  revoked: "text-[#f87171] border-[#f87171]/40",
  expired: "text-[#85888f] border-[#26282e]",
};

// A token under a new name. An account that already exists gets one from the
// Accounts tab, by its id: a typed name must never pick an account.
function IssueForm({ onSecret, onDone, maxGrant }) {
  const [name, setName] = useState("");
  const [runs, setRuns] = useState("2");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const submit = async (e) => {
    e.preventDefault();
    const problem = runsProblem(runs, maxGrant);
    if (problem) return setError(problem);
    setBusy(true);
    setError(null);
    try {
      const res = await post("/admin/tokens", { identifier: name.trim(), runs: Number(runs) });
      onSecret({ tokenId: res.token_id, token: res.token, identifier: res.identifier, profileId: res.profile_id });
      setName("");
    } catch (err) {
      // Never retried here: the token may exist already.
      setError(unsettled(err) ? ISSUE_NO_REPLY : errorText(err));
    } finally {
      setBusy(false);
      onDone();
    }
  };

  return (
    <form onSubmit={submit} className={`${CARD} p-3 space-y-2`}>
      <div className="text-[12px] text-[#85888f]">{ISSUE_HELP}</div>
      <div className="flex flex-wrap items-center gap-2">
        <input value={name} onChange={(e) => setName(e.target.value)} placeholder="name" aria-label="name" className={`${INPUT} flex-1 min-w-[10rem]`} />
        <input type="number" min={1} max={maxGrant} value={runs} onChange={(e) => setRuns(e.target.value)} aria-label="runs" className={`${INPUT} w-20`} />
        <button type="submit" disabled={busy || !name.trim()} className={GREEN}>
          {busy ? "issuing…" : "Issue token"}
        </button>
      </div>
      <ErrorLine>{error}</ErrorLine>
    </form>
  );
}

export default function AdminTokens({ active, onSecret, onChanged, onAudit, onDead, onDoubt, maxGrant, deletions = 0 }) {
  const [status, setStatus] = useState("");
  const [typed, setTyped] = useState("");
  const [q, setQ] = useState("");
  const [confirm, setConfirm] = useState(null); // {id, action}
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [note, setNote] = useState(null);

  const list = usePaged(
    (cursor, limit) => {
      const query = queryString({ status, q, cursor, limit });
      return get(`/admin/tokens${query}`).then((r) => ({ rows: r.tokens || [], total: r.total, next: r.next_cursor }));
    },
    `${status}|${q}`,
    active
  );
  // An account was deleted: its rows are gone from the server.
  useEffect(() => {
    if (deletions) list.reload();
  }, [deletions]); // eslint-disable-line react-hooks/exhaustive-deps

  const changed = () => {
    list.reload(); // a revoke reply has a different shape from a row: re-read
    onChanged();
  };

  const act = async (row, action) => {
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      if (action === "revoke") {
        const res = await post(`/admin/tokens/${encodeURIComponent(row.id)}/revoke`);
        onDead(row.id); // a card still showing this token must not be handed over
        setNote(`${revokedToken(row.identifier)}${res.had_password ? ` ${PASSWORD_ENDED}` : ""}`);
      } else {
        const res = await post(`/admin/tokens/${encodeURIComponent(row.id)}/reissue`);
        onDead(row.id);
        onSecret({
          tokenId: res.token_id,
          token: res.token,
          identifier: res.identifier,
          profileId: res.profile_id,
          note: res.had_password ? REISSUE_PASSWORD_GONE : null,
        });
      }
    } catch (err) {
      // 409: already revoked or replaced elsewhere, so a card showing it is dead.
      if (err.status === 409) onDead(row.id);
      else if (unsettled(err)) onDoubt(row.id);
      setError(unsettled(err) ? (action === "revoke" ? REVOKE_NO_REPLY : REISSUE_NO_REPLY) : errorText(err));
    } finally {
      setBusy(false);
      setConfirm(null);
      changed();
    }
  };

  const search = (e) => {
    e.preventDefault();
    setQ(typed.trim());
  };

  return (
    <div className="space-y-3">
      <IssueForm onSecret={onSecret} onDone={changed} maxGrant={maxGrant} />

      <form onSubmit={search} className="flex flex-wrap items-center gap-2">
        {STATUSES.map(([value, label]) => (
          <button
            key={label}
            type="button"
            onClick={() => setStatus(value)}
            className={`${NEUTRAL} ${status === value ? "!text-[#d7d9de] !border-[#85888f]" : ""}`}
          >
            {label}
          </button>
        ))}
        <input value={typed} onChange={(e) => setTyped(e.target.value)} placeholder="name or token id" aria-label="search tokens" className={`${INPUT} flex-1 min-w-[10rem]`} />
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
            {list.total} token{list.total === 1 ? "" : "s"}
          </div>
        )}
        {(list.rows || []).map((r) => (
          <div key={r.id} className={ROW}>
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <span className="flex flex-wrap items-center gap-2">
                  <span className="text-[13px] text-[#d7d9de] break-all">{r.identifier}</span>
                  <Tag tone={TONE[r.status]}>{r.status}</Tag>
                  {/* The server's messages and the log name tokens by id. */}
                  <span className="text-[11px] text-[#5c5f66] break-all">
                    {r.id}
                    {r.prefix ? ` · ${r.prefix}…` : ""}
                  </span>
                </span>
                <div className="text-[11px] text-[#85888f] mt-0.5 break-words">
                  {[runsLeftText(r.runs_remaining), runsUsedText(r.runs_allowed, r.runs_remaining)].filter(Boolean).join(" · ")} · made {when(r.created)} · last used {when(r.last_used_at)}
                  {r.expires_at ? ` · expires ${when(r.expires_at)}` : ""}
                  {r.revoked_at ? ` · revoked ${when(r.revoked_at)}${r.revoked_by ? ` by ${r.revoked_by}` : ""}` : ""}
                </div>
              </div>
              {confirm?.id !== r.id && (
                <div className="flex gap-2 shrink-0">
                  {r.profile_id && (
                    <button type="button" onClick={() => onAudit(r.profile_id)} className={NEUTRAL}>Log</button>
                  )}
                  <button type="button" disabled={busy} onClick={() => setConfirm({ id: r.id, action: "reissue" })} className={NEUTRAL}>
                    Reissue
                  </button>
                  {r.status !== "revoked" && (
                    <button type="button" disabled={busy} onClick={() => setConfirm({ id: r.id, action: "revoke" })} className={DANGER}>
                      Revoke
                    </button>
                  )}
                </div>
              )}
            </div>
            {confirm?.id === r.id && (
              <Confirm
                text={confirm.action === "revoke" ? revokeConfirm(r.identifier) : reissueConfirm(r.identifier)}
                yes={confirm.action === "revoke" ? "Revoke" : "Reissue"}
                busy={busy}
                onYes={() => act(r, confirm.action)}
                onNo={() => setConfirm(null)}
              />
            )}
          </div>
        ))}
        <ListFooter list={list} empty="no tokens match" />
      </div>
    </div>
  );
}
