import React, { useState } from "react";
import { useAuth } from "../AuthContext.jsx";
import { copyText } from "../clipboard.js";
import {
  SALVAGED_HEADING, SALVAGED_HELP, SALVAGED_DISMISS, SALVAGED_DISMISS_ALL, salvagedNumber,
} from "../copy.js";

// The CV edits that were unsaved when a session ended (AuthContext.endSession),
// shown after the same account signs in again, until dismissed. Renders nothing
// when there is none, and while signed out: AuthContext hands the text out only
// to a signed-in page, and holds the reload prompt itself.
export default function SalvagedEdit({ className = "m-4" }) {
  const { salvagedEdits, dismissSalvagedEdit } = useAuth();
  const [copied, setCopied] = useState(null); // index of the one just copied

  if (salvagedEdits == null) return null;

  const copy = async (i) => {
    setCopied((await copyText(salvagedEdits[i])) ? i : null);
    setTimeout(() => setCopied(null), 1500);
  };

  return (
    <div className={`border border-[#e8b44c]/40 bg-[#131518] rounded p-4 ${className}`}>
      <div className="flex items-center justify-between mb-2">
        <span className="text-[#e8b44c] text-[12px]">{SALVAGED_HEADING}</span>
        <button
          onClick={dismissSalvagedEdit}
          className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] text-[12px] hover:text-[#d7d9de] hover:border-[#3a3d44]"
        >
          {salvagedEdits.length > 1 ? SALVAGED_DISMISS_ALL : SALVAGED_DISMISS}
        </button>
      </div>
      <div className="text-[12px] text-[#e8b44c] mb-2">⚑ {SALVAGED_HELP}</div>
      {salvagedEdits.map((text, i) => (
        <div key={i} className={i ? "mt-3" : ""}>
          <div className="flex items-center justify-between mb-1">
            <span className="text-[11px] text-[#5c5f66]">
              {salvagedEdits.length > 1 ? salvagedNumber(i, salvagedEdits.length) : ""}
            </span>
            <button
              onClick={() => copy(i)}
              className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] text-[12px] hover:text-[#d7d9de] hover:border-[#3a3d44]"
            >
              {copied === i ? "copied ✓" : "Copy"}
            </button>
          </div>
          <pre className="text-[12px] text-[#d7d9de] whitespace-pre-wrap bg-[#0b0c0e] border border-[#26282e] rounded p-3 max-h-60 overflow-y-auto">
            {text}
          </pre>
        </div>
      ))}
    </div>
  );
}
