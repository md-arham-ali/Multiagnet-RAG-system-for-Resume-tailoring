import React, { useState } from "react";
import { renderArtifact } from "./StatePanel.jsx";
import { copyText } from "../clipboard.js";
import { download as downloadFromApi } from "../api.js";
import {
  STUB_NOTE, FACT_CHECK_PENDING, FINAL_APPROVED, FINAL_APPROVED_EDITED, FINAL_NOT_APPROVED,
  FINAL_APPROVED_EDITED_OTHERS, FINAL_NOT_APPROVED_OTHERS, FINAL_DELETE_CONFIRM_OTHERS,
  FINAL_LABEL_EARLY, FINAL_ENDED_EARLY, FINAL_LABEL_NOT_APPROVED, finalSavedAs, finalDownloadFallback, finalDownloadRefused,
  FINAL_DELETE_SAVED, FINAL_DELETE_CONFIRM, FINAL_DELETED, FINAL_APPROVED_DELETED, finalDeleteFailed,
  CV_TEXT_ERASED, finalDownloadFailed, FINAL_NOT_APPROVED_ERASED, FINAL_NOT_APPROVED_ERASED_OTHERS,
  FINAL_DELETE_CONFIRM_ERASED, FINAL_DELETE_CONFIRM_ERASED_OTHERS,
} from "../copy.js";

// Fold a saved event trail back into the two artifacts that make up the
// deliverable. Used for finished live runs and for past runs opened from Runs.
export function extractFinalArtifacts(events) {
  let document = null;
  let verifier = null;
  let stub = false;
  let verifierStub = false;
  let final = null;
  let outcome = null; // how the run ended; null only if the trail has no end event
  for (const ev of events || []) {
    // Your own edit at the final review replaces the Writer's last draft.
    if (ev.type === "document_edited") {
      document = ev.artifact;
      stub = false;
    }
    if (ev.type === "run_done") {
      final = ev.final || null;
      outcome = "done";
    }
    // final on run_error: a CV saved before a later step failed, once the backend sends it.
    if (ev.type === "run_error") {
      final = ev.final || null;
      outcome = "error";
    }
    if (ev.type === "run_stopped") outcome = "stopped";
    if (ev.type !== "node_done") continue;
    if (ev.node === "document") {
      document = ev.artifact;
      stub = !!ev.stub; // absent in logs written before the backend sent it
    }
    if (ev.node === "verifier") {
      verifier = ev.artifact;
      verifierStub = !!ev.stub;
    }
  }
  return { document, verifier, stub, verifierStub, final, outcome };
}

const FILE_NAMES = { cv: "cv.txt", cover_letter: "cover-letter.txt" };

// A saved file's own name: final.export holds paths relative to the outputs
// folder ("<owner>/<date>_<run>_<role>.md").
const baseName = (path) => path.split("/").pop();

// How the final review ended. Null for runs logged before it was recorded.
function reviewStatus(review, foreign, erased) {
  if (!review) return null;
  if (!review.approved) {
    // An erased run has no text left to copy or download, so don't offer it.
    const text = erased
      ? foreign ? FINAL_NOT_APPROVED_ERASED_OTHERS : FINAL_NOT_APPROVED_ERASED
      : foreign ? FINAL_NOT_APPROVED_OTHERS : FINAL_NOT_APPROVED;
    return { text, tone: "text-[#e8b44c]", mark: "⚑" };
  }
  const edited = foreign ? FINAL_APPROVED_EDITED_OTHERS : FINAL_APPROVED_EDITED;
  return { text: review.edited ? edited : FINAL_APPROVED, tone: "text-[#4ade80]", mark: "✓" };
}

// The thing the whole pipeline exists to produce. Deliberately not
// renderArtifact("document", …) — that one caps the body at max-h-64 because it
// is a summary card. Here you get the whole document, copyable and downloadable.
// saved: the server's own word on whether the saved copy still exists (the run
// list's `saved`); the log's final.export never changes after a delete, so it
// can't say. Undefined (a live run, an older server) means "trust final.export".
// onDeleteSaved: given only where deleting makes sense (a past run in Runs).
// erased: the run's CV was deleted, so there is no text; a saved tailored CV is
// still on the server, and this stays the place to download or delete it.
export default function FinalOutput({
  document: documentArtifact, verifier, verifierStub, stub, final, runId, outcome, saved, onDeleteSaved,
  foreign = false, erased = false,
}) {
  const [copied, setCopied] = useState(false);
  const [downloadError, setDownloadError] = useState(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState(null);
  const doc = documentArtifact?.document;
  // An erased run that never wrote a draft gets no card.
  if (!doc && !(erased && (documentArtifact || final?.export))) return null;

  const content = erased ? "" : doc.content || "";
  const flags = erased ? [] : doc.unsupported_flags || [];
  const status = reviewStatus(final?.review, foreign, erased);
  // The approved CV was saved on the server as .md and .txt; download those
  // copies, so what you get is exactly what was kept. Otherwise (not approved,
  // older runs) the text on this page.
  const exported = runId && final?.export && saved !== false ? final.export : null;
  // Once deleted, the server also nulls final.export in the stored log, so a
  // reopened run is told by `saved` and an approved review, not by the export.
  // export_deleted_at: the log's own mark, for a screen with no `saved` to go by.
  const deletedCopy = !!final?.review?.approved && ((!!runId && saved === false) || !!final?.export_deleted_at);
  if (status && deletedCopy) status.text = FINAL_APPROVED_DELETED;
  // A draft nobody approved isn't the deliverable. Either the run stopped or
  // failed before anything was saved, or it finished with the final review not
  // approving (a reject at the revision limit). Logs from before the review was
  // recorded have no review, so they keep "final output".
  const endedEarly = (outcome === "stopped" || outcome === "error") && !final?.export && !deletedCopy;
  const notApproved = !endedEarly && final?.review && !final.review.approved;
  const draftOnly = endedEarly || notApproved;

  const copy = async () => {
    setCopied(await copyText(content));
    setTimeout(() => setCopied(false), 1500);
  };

  // fmt: "md" or "txt" for a saved copy, null for this page's text.
  const download = async (fmt) => {
    setDownloadError(null);
    const path = fmt ? exported?.[fmt] : null;
    if (path) {
      try {
        await downloadFromApi(`/runs/${runId}/document?fmt=${fmt}`, baseName(path));
        return;
      } catch (err) {
        const why = err.detail || err.message || "download failed";
        // A refusal (not yours, or an admin's download the server couldn't
        // record, DEC-400) is not a failed download: save nothing.
        if (err.status === 403 || err.status === 503) {
          setDownloadError(finalDownloadRefused(why));
          return;
        }
        setDownloadError(erased ? finalDownloadFailed(why) : finalDownloadFallback(why));
      }
    }
    if (erased) return;
    const url = URL.createObjectURL(new Blob([content], { type: "text/plain" }));
    const a = window.document.createElement("a");
    a.href = url;
    a.download = path ? baseName(path) : FILE_NAMES[doc.kind] || "document.txt";
    a.click();
    URL.revokeObjectURL(url);
  };

  const removeSaved = async () => {
    setDeleting(true);
    setDeleteError(null);
    try {
      await onDeleteSaved();
      setConfirmDelete(false);
    } catch (err) {
      setDeleteError(finalDeleteFailed(err.detail || err.message || "try again"));
    } finally {
      setDeleting(false);
    }
  };

  const buttonClass =
    "px-3 py-1 rounded border border-[#26282e] text-[#85888f] text-[12px] hover:text-[#d7d9de] hover:border-[#3a3d44]";

  const border = draftOnly ? "border-[#e8b44c]/40" : erased && !exported ? "border-[#26282e]" : "border-[#4ade80]/40";

  return (
    <div className={`border ${border} bg-[#131518] rounded p-5`}>
      <div className="flex items-center justify-between mb-3">
        <div>
          {erased && !exported ? (
            <span className="text-[#85888f] text-[12px]">output</span>
          ) : draftOnly ? (
            <span className="text-[#e8b44c] text-[12px]">{notApproved ? FINAL_LABEL_NOT_APPROVED : FINAL_LABEL_EARLY}</span>
          ) : (
            <span className="text-[#4ade80] text-[12px]">final output</span>
          )}
          <span className="text-[#5c5f66] text-[12px]"> · {doc?.kind || "document"}</span>
        </div>
        <div className="flex gap-2">
          {!erased && (
            <button onClick={copy} className={buttonClass}>
              {copied ? "copied ✓" : "Copy"}
            </button>
          )}
          {exported ? (
            <>
              <button onClick={() => download("md")} className={buttonClass}>
                Download .md
              </button>
              <button onClick={() => download("txt")} className={buttonClass}>
                Download .txt
              </button>
            </>
          ) : erased ? null : (
            <button onClick={() => download(null)} className={buttonClass}>
              Download
            </button>
          )}
        </div>
      </div>

      {status && (
        <div className={`text-[12px] mb-2 ${status.tone}`}>{status.mark} {status.text}</div>
      )}
      {exported?.md && (
        <div className="text-[12px] text-[#5c5f66] mb-2">{finalSavedAs(baseName(exported.md).replace(/\.md$/, ""))}</div>
      )}
      {erased && <div className="text-[12px] text-[#85888f] mb-2">{CV_TEXT_ERASED}</div>}
      {endedEarly && !erased && <div className="text-[12px] text-[#e8b44c] mb-2">⚑ {FINAL_ENDED_EARLY}</div>}
      {downloadError && <div className="text-[12px] text-[#f87171] mb-2">{downloadError}</div>}
      {deletedCopy && !erased && <div className="text-[12px] text-[#5c5f66] mb-2">{FINAL_DELETED}</div>}
      {exported && onDeleteSaved &&
        (confirmDelete ? (
          <div className="flex items-center gap-3 mb-2 text-[12px]">
            <span className="text-[#e8b44c]">{erased
                ? foreign ? FINAL_DELETE_CONFIRM_ERASED_OTHERS : FINAL_DELETE_CONFIRM_ERASED
                : foreign ? FINAL_DELETE_CONFIRM_OTHERS : FINAL_DELETE_CONFIRM}</span>
            <button
              disabled={deleting}
              onClick={removeSaved}
              className="px-2.5 py-1 rounded border border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10 disabled:opacity-40"
            >
              {deleting ? "deleting…" : "Delete"}
            </button>
            <button disabled={deleting} onClick={() => setConfirmDelete(false)} className={buttonClass}>
              Keep
            </button>
          </div>
        ) : (
          <button onClick={() => setConfirmDelete(true)} className={`${buttonClass} mb-2`}>
            {FINAL_DELETE_SAVED}
          </button>
        ))}
      {deleteError && <div className="text-[12px] text-[#f87171] mb-2">{deleteError}</div>}

      {stub && !erased && (
        <div className="text-[12px] text-[#e8b44c] mb-2">⚑ {STUB_NOTE}</div>
      )}

      {!erased && (
        <pre className="text-[13px] text-[#d7d9de] whitespace-pre-wrap bg-[#0b0c0e] border border-[#26282e] rounded p-3">
          {content || "(empty document)"}
        </pre>
      )}

      {flags.map((f, i) => (
        <div key={i} className="text-[12px] text-[#f87171] mt-1">⚑ {f}</div>
      ))}

      {verifier && !erased && (
        <div className="mt-4 pt-4 border-t border-[#26282e]">
          <div className="text-[12px] text-[#85888f] mb-2">Fact check</div>
          {verifierStub ? (
            <div className="text-[12px] text-[#e8b44c]">⚑ {FACT_CHECK_PENDING}</div>
          ) : (
            renderArtifact("verifier", verifier)
          )}
        </div>
      )}
    </div>
  );
}
