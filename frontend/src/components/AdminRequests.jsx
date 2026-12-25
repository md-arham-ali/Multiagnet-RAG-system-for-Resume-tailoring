import React, { useEffect, useState } from "react";
import { get, post, queryString } from "../api.js";
import { usePaged } from "../usePaged.js";
import {
  CARD, ROW, NEUTRAL, GREEN, DANGER, INPUT, when, errorText, unsettled,
  Tag, Confirm, Note, ErrorLine, ListFooter,
} from "./adminUi.jsx";
import {
  REQUEST_TOPUP_TAG, REQUEST_PASSWORD_TAG, sameNamePending, approvedPassword, approvedTopup,
  rejectedRequest, rejectConfirm, APPROVE_CONTESTED, APPROVE_NO_REPLY, REJECT_NO_REPLY, REQUESTS_CHANGED,
} from "../copy.js";

const STATUSES = [["pending", "pending"], ["approved", "approved"], ["rejected", "rejected"], ["", "all"]];
const KINDS = [["", "every kind"], ["signup", "sign-ups"], ["topup", "run requests"]];
const STATUS_TONE = { approved: "text-[#4ade80]", rejected: "text-[#f87171]" };

// Sign-ups and requests for more runs. onSecret receives a new token (a
// token-only sign-up); onChanged brings the counts up to date. waiting: the
// polled count; showWaiting changes when the console's banner asks to see them.
export default function AdminRequests({ active, onSecret, onChanged, waiting, showWaiting, deletions = 0 }) {
  const [status, setStatus] = useState("pending");
  const [kind, setKind] = useState("");
  const [busy, setBusy] = useState(null);
  const [confirm, setConfirm] = useState(null); // {id, action}
  const [error, setError] = useState(null);
  const [note, setNote] = useState(null);

  useEffect(() => {
    if (!showWaiting) return;
    setStatus("pending");
    setKind("");
  }, [showWaiting]);

  const list = usePaged(
    () => {
      const query = queryString({ status, kind });
      return get(`/auth/requests${query}`).then((r) => ({ rows: r.requests || [] }));
    },
    `${status}|${kind}`,
    active
  );
  // An account was deleted: its rows are gone from the server.
  useEffect(() => {
    if (deletions) list.reload();
  }, [deletions]); // eslint-disable-line react-hooks/exhaustive-deps

  // Read the count whenever the list is read, so the two are compared fairly.
  useEffect(() => {
    if (active) onChanged();
  }, [active, status, kind]);

  // The list is not reloaded under your pointer: say that they differ instead.
  const behind =
    kind === "" && (status === "pending" || status === "") && !!list.rows && waiting !== null &&
    list.rows.filter((r) => r.status === "pending").length !== waiting;

  // An approval answers one of three ways (backend/auth/store.py:
  // approve_request): a token to hand over (token-only sign-up), a password
  // account (no token), or runs added to an existing account (top-up).
  const resolve = async (row, action) => {
    const { id, identifier } = row;
    setBusy(id);
    setError(null);
    setNote(null);
    try {
      const res = await post(`/auth/requests/${id}/${action}`, {});
      if (action !== "approve") setNote(rejectedRequest(identifier));
      // The token is put on screen before anything else is asked of the server:
      // this reply is the only place it will ever be.
      else if (res.token) onSecret({ tokenId: res.id, token: res.token, identifier, profileId: res.profile_id });
      else setNote(res.password_account ? approvedPassword(identifier) : approvedTopup(identifier, res.runs_remaining));
    } catch (err) {
      setError(unsettled(err) ? (action === "approve" ? APPROVE_NO_REPLY : REJECT_NO_REPLY) : errorText(err));
    } finally {
      setBusy(null);
      setConfirm((c) => (c?.id === id ? null : c));
      list.reload(); // after a 409 too: someone else decided it
      onChanged();
    }
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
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
        <select value={kind} onChange={(e) => setKind(e.target.value)} className={INPUT} aria-label="kind of request">
          {KINDS.map(([value, label]) => (
            <option key={label} value={value}>{label}</option>
          ))}
        </select>
        <button type="button" onClick={() => { list.reload(); onChanged(); }} className={NEUTRAL}>Refresh</button>
      </div>
      {behind && <div className="text-[12px] text-[#e8b44c]">{REQUESTS_CHANGED}</div>}

      {note && <Note onClose={() => setNote(null)}>{note}</Note>}
      <ErrorLine>{error}</ErrorLine>

      <div className={CARD}>
        {(list.rows || []).map((r) => (
          <div key={r.id} className={ROW}>
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <span className="flex flex-wrap items-center gap-2">
                  <span className="text-[13px] text-[#d7d9de] break-all">{r.identifier}</span>
                  <span className="text-[11px] text-[#5c5f66]">{when(r.created)}</span>
                  {r.kind === "topup" && <Tag>{REQUEST_TOPUP_TAG}</Tag>}
                  {r.has_password && <Tag>{REQUEST_PASSWORD_TAG}</Tag>}
                  {r.status !== "pending" && (
                    <span className={`text-[12px] ${STATUS_TONE[r.status] || ""}`}>
                      {r.status} {r.resolved ? when(r.resolved) : ""}
                    </span>
                  )}
                </span>
                {r.note && <div className="text-[12px] text-[#85888f] mt-0.5 break-words">{r.note}</div>}
                {r.same_name_pending > 0 && (
                  <div className="text-[12px] text-[#e8b44c] mt-0.5">⚑ {sameNamePending(r.same_name_pending)}</div>
                )}
              </div>
              {r.status === "pending" && confirm?.id !== r.id && (
                <div className="flex gap-2 shrink-0">
                  <button
                    type="button"
                    disabled={busy !== null}
                    // Only one claimant can have a name, so a contested one asks first.
                    onClick={() => (r.same_name_pending > 0 ? setConfirm({ id: r.id, action: "approve" }) : resolve(r, "approve"))}
                    className={GREEN}
                  >
                    Approve
                  </button>
                  <button
                    type="button"
                    disabled={busy !== null}
                    onClick={() => setConfirm({ id: r.id, action: "reject" })}
                    className={DANGER}
                  >
                    Reject
                  </button>
                </div>
              )}
            </div>
            {confirm?.id === r.id && (
              <Confirm
                text={confirm.action === "approve" ? APPROVE_CONTESTED : rejectConfirm(r)}
                yes={confirm.action === "approve" ? "Approve this one" : "Reject"}
                busy={busy === r.id}
                disabled={busy !== null}
                onYes={() => resolve(r, confirm.action)}
                onNo={() => setConfirm(null)}
              />
            )}
          </div>
        ))}
        <ListFooter list={list} empty={status === "pending" ? "no requests waiting" : "nothing here"} />
      </div>
    </div>
  );
}
