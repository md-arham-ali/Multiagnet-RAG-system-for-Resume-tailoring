import React from "react";

// Pieces the admin console's tabs share.
const BUTTON = "px-2.5 py-1 rounded border text-[12px] disabled:opacity-40";
export const NEUTRAL = `${BUTTON} border-[#26282e] text-[#85888f] hover:text-[#d7d9de] hover:border-[#3a3d44]`;
export const GREEN = `${BUTTON} border-[#4ade80]/40 text-[#4ade80] hover:bg-[#4ade80]/10`;
export const DANGER = `${BUTTON} border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10`;
export const INPUT =
  "bg-[#0b0c0e] border border-[#26282e] rounded px-2 py-1 text-[12px] text-[#d7d9de] outline-none focus:border-[#3a3d44]";
export const CARD = "border border-[#26282e] bg-[#131518] rounded";
export const ROW = "px-3 py-2.5 border-b border-[#26282e] last:border-b-0";

export const when = (iso) => (iso ? iso.slice(0, 16).replace("T", " ") : "—");

// The server's own sentence, without the status number.
export const errorText = (err) => err.detail || err.message || "something went wrong";

// No answer that settles whether a change happened: unreachable, a reply whose
// body couldn't be read (no status), or a proxy or server error. The backend's
// own 503 is the one "nothing was changed".
export const unsettled = (err) => !err.status || (err.status >= 500 && err.status !== 503);

export function Tag({ children, tone = "text-[#85888f] border-[#26282e]" }) {
  return <span className={`text-[11px] border rounded px-1.5 ${tone}`}>{children}</span>;
}

// An inline confirm: what will happen, then the button that does it. No modals.
// busy: this one is running. disabled: another change is, so wait.
export function Confirm({ text, yes, onYes, onNo, busy, disabled = false, yesDisabled = false }) {
  return (
    <div className="flex flex-wrap items-center gap-2 mt-1.5">
      <span className="w-full text-[12px] text-[#e8b44c] break-words">{text}</span>
      <button type="button" disabled={busy || disabled || yesDisabled} onClick={onYes} className={DANGER}>
        {busy ? "working…" : yes}
      </button>
      <button type="button" disabled={busy || disabled} onClick={onNo} className={NEUTRAL}>
        Cancel
      </button>
    </div>
  );
}

// What a change did, until dismissed or replaced.
export function Note({ children, onClose }) {
  return (
    <div className="flex items-start gap-3 border border-[#4ade80]/40 bg-[#131518] rounded p-3">
      <span className="flex-1 min-w-0 text-[12px] text-[#4ade80] break-words">{children}</span>
      <button type="button" onClick={onClose} className="text-[11px] text-[#5c5f66] hover:text-[#d7d9de]">
        close ✕
      </button>
    </div>
  );
}

export function ErrorLine({ children }) {
  return children ? <div className="text-[12px] text-[#f87171] break-words">{children}</div> : null;
}

// Under a usePaged list: loading, failed, empty, and the next page.
export function ListFooter({ list, empty }) {
  return (
    <>
      {list.error && (
        <div className="px-3 py-2 text-[12px] text-[#f87171] break-words">
          {errorText(list.error)}
          <button type="button" onClick={list.retry} className="ml-2 underline">try again</button>
        </div>
      )}
      {!list.rows && !list.error && <div className="px-3 py-4 text-[12px] text-[#5c5f66]">loading…</div>}
      {list.rows && list.rows.length === 0 && !list.next && (
        <div className="px-3 py-4 text-[12px] text-[#5c5f66]">{empty}</div>
      )}
      {list.next && (
        <div className="px-3 py-2">
          <button type="button" disabled={list.loading} onClick={list.more} className={NEUTRAL}>
            {list.loading ? "loading…" : "load more"}
          </button>
        </div>
      )}
    </>
  );
}
