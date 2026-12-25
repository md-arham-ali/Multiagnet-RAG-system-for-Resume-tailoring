import React, { useEffect, useRef, useState } from "react";
import { copyText } from "../clipboard.js";
import { Confirm, NEUTRAL } from "./adminUi.jsx";
import { tokenIssuedFor, SECRET_ONCE, SECRET_COPY_FAILED, SECRET_HIDE_CONFIRM, SECRET_HIDE } from "../copy.js";

// A raw token, in the one reply that ever carries it. The whole value is on
// screen and selectable, so it can be copied by hand when the clipboard is
// refused (a page served over plain HTTP).
export default function SecretReveal({ secret, onDismiss }) {
  const [copied, setCopied] = useState(null); // null: not tried; true; false: failed
  const [confirming, setConfirming] = useState(false);
  const card = useRef(null);
  // The row acted on may be far down the page: bring the new token into view.
  useEffect(() => {
    card.current?.scrollIntoView({ block: "nearest" });
  }, []);

  const copy = async () => {
    const ok = await copyText(secret.token);
    setCopied(ok);
    if (ok) setTimeout(() => setCopied(null), 1500);
  };

  return (
    <div ref={card} className="border border-[#4ade80]/40 bg-[#131518] rounded p-4">
      <div className="text-[12px] text-[#4ade80] mb-1 break-words">
        {tokenIssuedFor(secret.identifier)} <span className="text-[#5c5f66]">· {secret.tokenId}</span>
      </div>
      <p className="text-[12px] text-[#85888f] mb-2">{SECRET_ONCE}</p>
      {secret.note && <p className="text-[12px] text-[#e8b44c] mb-2">{secret.note}</p>}
      <div className="flex flex-wrap items-start gap-2">
        <code className="flex-1 min-w-0 break-all select-all bg-[#0b0c0e] border border-[#26282e] rounded px-2 py-1.5 text-[12px] text-[#d7d9de]">
          {secret.token}
        </code>
        <button type="button" onClick={copy} className={NEUTRAL}>
          {copied ? "copied ✓" : "Copy"}
        </button>
        <button type="button" onClick={() => setConfirming(true)} className={NEUTRAL}>
          Hide
        </button>
      </div>
      {copied === false && <div className="text-[12px] text-[#f87171] mt-2">{SECRET_COPY_FAILED}</div>}
      {confirming && (
        <Confirm text={SECRET_HIDE_CONFIRM} yes={SECRET_HIDE} onYes={onDismiss} onNo={() => setConfirming(false)} />
      )}
    </div>
  );
}
