import React from "react";
import { RUN_ERROR_DETAILS, RUN_ERROR_DETAILS_NOTE } from "../copy.js";

// A folded block for a run's raw error text (see copy.js RUN_FAILED_PLAIN):
// closed by default, so the plain sentence is what a user reads first.
export default function ErrorDetails({ text }) {
  return (
    <details className="mt-1 text-[11px]">
      <summary className="cursor-pointer text-[#5c5f66] hover:text-[#85888f]">{RUN_ERROR_DETAILS}</summary>
      <div className="text-[#5c5f66] mt-1">{RUN_ERROR_DETAILS_NOTE}</div>
      <pre className="mt-1 whitespace-pre-wrap break-words text-[#85888f] bg-[#0b0c0e] border border-[#26282e] rounded p-2 max-h-40 overflow-y-auto">
        {text}
      </pre>
    </details>
  );
}
