import React, { useEffect, useState } from "react";
import { useShownSecret, peekLostNames, clearLostNames } from "../shownSecret.js";
import { waitingCount } from "../useAdminSummary.js";
import AdminRequests from "./AdminRequests.jsx";
import AdminTokens from "./AdminTokens.jsx";
import AdminAccounts from "./AdminAccounts.jsx";
import AdminAudit from "./AdminAudit.jsx";
import SecretReveal from "./SecretReveal.jsx";
import { CARD, NEUTRAL, errorText } from "./adminUi.jsx";
import { MAX_GRANT, ADMIN_SUBTITLE, waitingBanner, COUNTS_UNAVAILABLE, lostTokens, SECRET_IN_DOUBT } from "../copy.js";

const TABS = [["requests", "Requests"], ["tokens", "Tokens"], ["accounts", "Accounts"], ["audit", "Audit log"]];

function Tile({ label, value, tone = "text-[#d7d9de]" }) {
  return (
    <div className={`${CARD} px-3 py-2`}>
      <div className={`text-[18px] ${tone}`}>{value ?? "—"}</div>
      <div className="text-[11px] text-[#5c5f66]">{label}</div>
    </div>
  );
}

// The admin console: counts, then one tab each for requests, tokens, accounts
// and the audit log. New tokens are held here, above the tabs, so switching tab
// or a failed list never hides one. summary: GET /admin/summary, polled by
// Shell for the sidebar badge; onChanged re-reads it.
export default function AdminPanel({ active, summary, summaryError, onChanged, onAccountDeleted }) {
  const [tab, setTab] = useState("requests");
  const [secrets, setSecrets] = useState([]);
  const [auditTarget, setAuditTarget] = useState(null); // {profileId, n}
  const [showWaiting, setShowWaiting] = useState(0);
  // Tokens that were on screen when an earlier sign-in ended: names only.
  const [lost, setLost] = useState(peekLostNames);
  useShownSecret(secrets.map((s) => s.identifier));

  useEffect(() => {
    if (active) onChanged();
  }, [active]);

  const reveal = (secret) => setSecrets((prev) => [secret, ...prev]);
  const dismiss = (tokenId) => setSecrets((prev) => prev.filter((s) => s.tokenId !== tokenId));
  // A change to this token got no answer: the shown value may be dead.
  const doubt = (tokenId) =>
    setSecrets((prev) => prev.map((s) => (s.tokenId === tokenId ? { ...s, note: SECRET_IN_DOUBT } : s)));
  // A deleted account's token on screen is dead, and other views may hold its
  // data. With no answer the delete may not have happened, so the token is only
  // marked: it is shown once.
  const [deletions, setDeletions] = useState(0);
  const accountDeleted = ({ id, display, unsure }) => {
    const flat = (name) => String(name || "").split(/\s+/).filter(Boolean).join(" ");
    const theirs = (s) => (s.profileId ? s.profileId === id : !!flat(display) && flat(s.identifier) === flat(display));
    setSecrets((prev) =>
      unsure
        ? prev.map((s) => (theirs(s) ? { ...s, note: SECRET_IN_DOUBT } : s))
        : prev.filter((s) => !theirs(s))
    );
    setDeletions((n) => n + 1);
    onAccountDeleted(id);
  };
  const openAudit = (profileId) => {
    setAuditTarget((prev) => ({ profileId, n: (prev?.n || 0) + 1 }));
    setTab("audit");
  };

  const waiting = waitingCount(summary);
  const requests = summary?.requests;
  const tokens = summary?.tokens;
  const shared = { onSecret: reveal, onChanged };
  const maxGrant = summary?.limits?.max_grant_runs || MAX_GRANT;

  return (
    <div className="p-4 md:p-6 max-w-5xl space-y-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h1 className="text-[15px] text-[#d7d9de]">Admin</h1>
        <span className="text-[11px] text-[#5c5f66]">{ADMIN_SUBTITLE}</span>
      </div>

      {lost.length > 0 && (
        <div className="flex items-start gap-3 border border-[#e8b44c]/40 bg-[#131518] rounded p-3">
          <span className="flex-1 min-w-0 text-[12px] text-[#e8b44c] break-words">{lostTokens(lost)}</span>
          <button
            type="button"
            onClick={() => {
              clearLostNames();
              setLost([]);
            }}
            className="text-[11px] text-[#5c5f66] hover:text-[#d7d9de]"
          >
            close ✕
          </button>
        </div>
      )}

      {secrets.map((s) => (
        <SecretReveal key={s.tokenId} secret={s} onDismiss={() => dismiss(s.tokenId)} />
      ))}

      <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
        <Tile label="sign-ups waiting" value={requests?.pending_signup} tone={requests?.pending_signup ? "text-[#e8b44c]" : undefined} />
        <Tile label="run requests waiting" value={requests?.pending_topup} tone={requests?.pending_topup ? "text-[#e8b44c]" : undefined} />
        <Tile label="accounts" value={summary?.accounts} />
        <Tile label="active tokens" value={tokens?.active} />
        <Tile label="used-up tokens" value={tokens?.used_up} />
        <Tile label="revoked tokens" value={tokens?.revoked} />
        <Tile label="expired tokens" value={tokens?.expired} />
      </div>
      {summaryError && (
        <div className="text-[12px] text-[#f87171]">
          {COUNTS_UNAVAILABLE} {errorText(summaryError)}
          <button type="button" onClick={onChanged} className="ml-2 underline">try again</button>
        </div>
      )}

      {waiting > 0 && tab !== "requests" && (
        <div className="flex flex-wrap items-center gap-3 border border-[#e8b44c]/40 bg-[#131518] rounded p-3">
          <span className="flex-1 text-[12px] text-[#e8b44c]">{waitingBanner(waiting)}</span>
          <button
            type="button"
            onClick={() => {
              setShowWaiting((n) => n + 1);
              setTab("requests");
            }}
            className={NEUTRAL}
          >
            Show requests
          </button>
        </div>
      )}

      <div className="flex flex-wrap gap-2 border-b border-[#26282e]">
        {TABS.map(([id, label]) => (
          <button
            key={id}
            type="button"
            onClick={() => setTab(id)}
            className={`px-3 py-1.5 text-[12px] border-b-2 ${
              tab === id ? "border-[#d7d9de] text-[#d7d9de]" : "border-transparent text-[#85888f] hover:text-[#d7d9de]"
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {/* All stay mounted, so a typed filter survives a tab switch; each reloads
          when it is shown. */}
      <div className={tab === "requests" ? "" : "hidden"}>
        <AdminRequests
          active={active && tab === "requests"}
          waiting={summary ? waiting : null}
          showWaiting={showWaiting}
          deletions={deletions}
          {...shared}
        />
      </div>
      <div className={tab === "tokens" ? "" : "hidden"}>
        <AdminTokens maxGrant={maxGrant} active={active && tab === "tokens"} onAudit={openAudit} onDead={dismiss} onDoubt={doubt} deletions={deletions} {...shared} />
      </div>
      <div className={tab === "accounts" ? "" : "hidden"}>
        <AdminAccounts maxGrant={maxGrant} active={active && tab === "accounts"} onAudit={openAudit} onDeleted={accountDeleted} {...shared} />
      </div>
      <div className={tab === "audit" ? "" : "hidden"}>
        <AdminAudit active={active && tab === "audit"} target={auditTarget} />
      </div>
    </div>
  );
}
