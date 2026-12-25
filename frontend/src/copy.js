// Plain-language strings shown to the user, kept in one place so the wording
// stays consistent and is easy to audit against context/design.md's
// jargon-free requirement. Internal agent ids and backend field names never
// reach the screen.

// Shown when the backend flags an artifact with `stub: true` — i.e. the agent
// that produced it is still a placeholder returning fixed example output.
export const STUB_NOTE = "placeholder output — this agent is not implemented yet";

// The follow-up questions at the second checkpoint (Evidence review). They ask
// about requirements the sample profile has no record of (EVIDENCE_SHARED, at
// the end of this file).
export const GAP_HEADING = "A few things the profile doesn't cover yet";
// Where a live answer goes: enrich() in agents/profile.py tidies it with the
// model, then save_gap_answers() in learning/profile_store.py writes the tidied
// text and the original answer to manual_entries.json, stamped with the run's
// account (since 2026-10-27, DEC-179), and embeds it into the `profile`
// collection. Runs drop other accounts' entries (DEC-179..181) and, since
// 2026-11-24, so does /search for a non-admin (backend DEC-264). The owner and
// an admin can read it. Change this if retrieval or search stops being scoped.
export const GAP_HELP =
  "Answer in your own words — anything left blank is skipped. Your answers are tidied up and saved to your own entries: only your runs use them as evidence, and only you and an admin can read them. Leave out anything private.";
export const GAP_REJECT_NOTE = "Rejecting discards these answers.";
// Demo mode never reads the typed text: its stand-in model returns one fixed
// answer, which stays in this run (enrich() saves only on a live run).
export const GAP_DEMO_NOTE =
  "Demo mode doesn't read what you type — if you answer anything, one fixed example answer stands in for it in this run only. Nothing is saved.";

// A checkpoint's form after it has been answered or refused. Once an answer is
// accepted, or the server says the review is no longer open (409), the form
// sends nothing more.
export const GATE_STATUS_SENT = "decision sent";
export const GATE_STATUS_CLOSED = "review closed";
export const GATE_SENT = "Decision sent — waiting for the run to pick it up.";
export const GATE_CLOSED = "This review is no longer open — the run has moved on, so this answer wasn't applied.";
// A 404 on the answer: the server process no longer holds the run. A paused run
// is never pruned (registry._prune drops finished runs only), so this means the
// server restarted. Its log is saved when a review opens (worker._persist), so
// POST /runs/{id}/resume rebuilds it at this same review, without spending a
// run (registry.resume). Pipeline's Resume, under this screen, does that.
export const GATE_GONE =
  "The server restarted and dropped this run, so this answer wasn't applied. Resume, below, picks the run back up at this review.";
export const GATE_CLOSED_EDIT_KEPT = "Your edited CV wasn't saved. It's still above — copy it if you want to keep it.";
export const GATE_UNREACHABLE = "Couldn't reach the server — your decision wasn't sent. Try again.";
export const GATE_EDIT_NOT_SAVED = "Your edit couldn't be saved:";
// A checkpoint that opened again: a reject sends the work back to the step that
// produced it, and this review reopens with that step's redone version.
export const gateReopened = (round) => `round ${round} · reopened with a redone version`;
// What a reject at checkpoints 1-3 really does today. None of the three steps
// reads the reason (only the Supervisor reads gate_feedback). The run has one
// budget of redos (max_revisions), and once it's spent decide() stops honouring
// a reject and simply moves on: the rejected version goes forward, and nothing
// on screen says so. Make this exact once gate_wait carries the round numbers.
// What the sign-in screen says after a credential stopped working
// (AuthContext.endSession, or a stored one refused at boot). The server's 401 is
// the same for expired, revoked and password-changed-elsewhere, so no cause is
// named. Revoking an account's access ends its password too (DEC-269), hence
// "ask an admin" if signing in fails. A token holder can only ask for a new one.
export const SESSION_ENDED = {
  user: "your session ended — sign in again. If that fails, ask an admin",
  admin: "your admin session ended — sign in again with your password, or paste the admin token",
  token: "your session ended — ask an admin for a new token",
};
export const PASSWORD_CHANGED = "password changed — sign in again with the new one";
// The exact redo budget, from gate_wait `revision` (redos used so far, counted
// across every review of the run) and `max_revisions` (utils/human_gate.py,
// GATE_FIELDS payload). decide() honours a reject only while revision < max, so
// left = max - revision says exactly what Reject will do. Absent on older logs,
// where GATE_REJECT_NOTE / FINAL_REJECT_NOTE (general wording) stay in use.
export const redoState = (revision, maxRevisions) =>
  Number.isFinite(revision) && Number.isFinite(maxRevisions) ? Math.max(0, maxRevisions - revision) : null;
export const GATE_REDOS_LEFT = (n) => `${n} redo${n === 1 ? "" : "s"} left in this run, shared by all the reviews.`;
export const GATE_REDO_LAST =
  "This is the last redo the run allows. Rejecting sends this step back once more; after that, a reject carries on with the version it gives you.";
export const GATE_REDO_NONE =
  "No redos left. Rejecting now won't redo this step: the run carries on with this version, exactly as if you had approved it.";
export const FINAL_REDO_LAST =
  "This is the last redo the run allows. Rejecting asks the writer for one more draft, written against your reason; after that, a reject ends the run without saving the CV.";
export const FINAL_REDO_NONE =
  "No redos left. Rejecting now ends the run without saving the CV — approve or edit this draft if you want it kept.";
export const REJECT_NOT_APPLIED =
  "A reject wasn't applied: no redos were left, so the run went on with that version.";
export const GATE_REJECT_NOTE =
  "Rejecting sends this step back to be redone. The redo reads your reason, but it is never counted as evidence. Each run allows only a few redos, counted across all reviews; once they're used, rejecting here lets the run carry on with this version.";
// Checkpoints 1-3 have no edit: an "edit" there records your note and moves the
// run on exactly like Approve (utils/human_gate.py, decide() in
// agents/supervisor.py). The button says so, and still sends "edit" so the
// audit trail keeps the difference. Rename again once these gates give "edit"
// a meaning of its own.
export const GATE_APPROVE_WITH_NOTE = "Approve with a note";
export const GATE_NOTE_NEEDED = "Write your note in the feedback box first.";
// Where the feedback box's text really goes. Every answer is saved in the run's
// own history (gate_done, the run log). Only the final review's answers reach
// agent memory (utils/final_review.record_learning), and only on live runs: a
// demo run's text is fixture output and is skipped on purpose.
export const FEEDBACK_LABEL_RUN = "Feedback (saved with this run's history)";
export const FEEDBACK_LABEL_KEPT = "Feedback (saved with this run and kept in your account's agent memory)";
export const FEEDBACK_LABEL_DEMO = "Feedback (saved with this run; demo runs aren't kept in agent memory)";
// A box's character count: under the feedback box once a note nears its limit,
// and under the CV editor always. At the limit the browser stops taking input
// and cuts a longer paste to fit, without a word. The page can't tell whether a
// paste was cut, so the text says what always happens.
export const charCount = (n, max) => {
  const count = `${n.toLocaleString()} / ${max.toLocaleString()} characters`;
  return n >= max ? `${count} — the limit: typing stops here, and a longer paste is cut to fit` : count;
};

// The final review (the last checkpoint), where the tailored CV is approved.
export const FINAL_CHANGES_HEADING = "What changed from your CV";
// Top-level `match_counts` on cv_link's node_done (backend/runs/worker.py:
// _match_counts), which the final review reads. When no line of the CV matched
// a profile record there is nothing for the writer to edit with, so the CV
// comes back mostly as it was — say so rather than let it look broken. Only the
// all-unmatched case is stated: the frontend can't justify a threshold below it.
export const FINAL_NOTHING_MATCHED =
  "None of your CV's lines matched a record in the profile, so the writer had no evidence to edit with. Expect the CV to come back mostly unchanged — add entries in Build Profile, then run again.";
export const FINAL_NO_CHANGES = "No lines were changed — this is your CV as it was.";
// The two lines of a change card. Words, not only red and green, tell them
// apart, which a red-green colour-blind reader can't do from the colours.
export const CHANGE_WAS = "was";
export const CHANGE_NOW = "now";
// The records a change cites (Edit.evidence_ids), with their text from this
// run's own steps. They come from the sample profile plus the account's own
// entries (EVIDENCE_SHARED), so "records", never "your evidence".
export const changeRecords = (n) => `records it cites (${n})`;
export const CHANGE_RECORD_MISSING = "its text isn't among this run's records";
// Above the CV editor. Saved as a file on every run once approved. On live runs
// only, each changed line is also written to agent memory as a before/after pair
// (utils/final_review.record_learning) — the user's own CV text, so say so
// plainly. Nothing reads agent memory back yet, so no "later runs learn" claim.
export const FINAL_EDIT_HELP =
  "Change anything you like. Your version becomes the final CV and is saved as a file — it is not checked again. The lines you change are also kept in your account's agent memory.";
export const FINAL_EDIT_HELP_DEMO =
  "Change anything you like. Your version becomes the final CV and is saved as a file — it is not checked again. Demo runs aren't kept in agent memory.";
export const FINAL_DISCARD_CONFIRM = "Discard your edits? The CV goes back to the draft.";
// "Reset to the draft" puts the Writer's draft back and keeps the editor open
// (Cancel closes it). It asks first, inline, like Cancel.
export const FINAL_RESET_CONFIRM = "Put the draft back? Your changes will be lost.";
// Above the editor's preview. render_markdown keeps the CV's text, not the PDF's
// styling, so the preview is a reading view, not how the file will look.
export const FINAL_PREVIEW_NOTE = "A reading view of the Markdown — not the PDF's layout.";
// Leaving the final review with an unsaved edit. Logging out and "new run" both
// unmount the review, and the browser's leave-page prompt fires only on a reload
// or a closed tab, so these two ask first, inline. No "save it first": saving
// works after a dropped connection (answers go over POST), but not once the
// server has lost the run (GATE_GONE), and this sentence shows in both cases.
export const UNSAVED_EDIT_LOGOUT = "Your edited CV isn't saved yet — logging out loses it.";
export const UNSAVED_EDIT_NEW_RUN = "Your edited CV isn't saved — starting a new run discards it.";
// What a reject at the final review really does today. Since 2026-10-23 the
// writer's redo reads the reason of the latest gate-4 reject (agents/document.py,
// REVISION NOTES; bugs_audit_fixed.md #76.1), so the note asks for one. With no
// reason the redo falls back to a generic note and comes back similar. Once the
// revision limit is reached, decide() stops honouring the reject and the run
// ends unsaved.
export const FINAL_REJECT_NOTE =
  "Rejecting asks the writer for another draft, written against your reason — say what to change, or the next draft will look much like this one. Once the revision limit is reached, rejecting ends the run without saving the CV.";
// Reject at the final review needs a reason: the writer's redo is written
// against it (agents/document.py), so an empty one only buys a similar draft.
export const FINAL_REJECT_NEEDED = "Say what to change in the box above, then reject.";
// The one reject that throws the CV away (no redos left) asks first.
export const FINAL_REJECT_ENDS_CONFIRM = "This ends the run and the CV isn't saved.";
export const FINAL_REJECT_ENDS_YES = "Reject and finish without saving";
export const FINAL_REJECT_ENDS_NO = "Back";
// The fact check is still a placeholder: say so instead of showing its fixed "pass".
// No "against your profile": the evidence is the sample profile plus whatever
// the user added, not a complete profile of their own (EVIDENCE_SHARED below).
export const FACT_CHECK_PENDING =
  "Not checked yet — the fact check is a placeholder in this version, so nothing here has been verified.";
// The final review's standing objection (gate_wait.standing_verdict, built
// 2026-10-22, utils/human_gate.py:standing_verdict). Present only when the
// Critic or the fact check still has something against the draft the user is
// about to approve. The frontend can't see why (the cause is a redo limit on
// the agents' side), so the wording doesn't say. A passing check is never
// sent, so a missing part means that checker has nothing outstanding — don't
// say "passed" for it.
export const STANDING_HEADING = "Still unresolved — check this before you approve";
export const STANDING_HELP =
  "The checks listed here still object to this draft. If you approve it as it is, it is saved with these points open.";
export const STANDING_CRITIC = "The reviewer still asks for:";
export const STANDING_VERIFIER = "The fact check still flags:";
export const STANDING_CLAIMS = "Claims it could not tie to a record";
export const STANDING_DO_NOT_CLAIM = "Wording the profile says not to use";
// A claim's `label` and a rubric item's `severity` are the checkers' own words;
// shown as a small tag, never translated, so nothing is claimed that they didn't say.
// "matched" prefixes the profile entry a do-not-claim hit was matched to.
export const STANDING_MATCHED = "matches the profile entry:";
// How a run ended. run_done, run_stopped and run_error all end the stream, but
// only run_done is a finished run; the other two must not read as one.
export const RUN_DONE = "run finished — saved to the audit trail (see Runs)";
export const RUN_STOPPED = "run stopped";
// Stop (POST /runs/{id}/stop, DEC-294). STOP_REASON is the server's own
// run_stopped reason for it (registry.STOP_REASON); a stop never gives the run
// back (backend owner decision C13, confirmed). Only a live run costs one.
export const STOP_REASON = "stopped on request";
export const RUN_STOPPED_ON_REQUEST = "run stopped on request";
export const STOP_RUN = "stop run";
export const STOP_RUN_CONFIRM = "Stop this run? It ends for good and can't be resumed.";
export const STOP_RUN_NO_REFUND = "The run it used isn't given back.";
export const STOP_RUN_OTHERS = "It belongs to another account.";
export const STOP_RUN_KEEPS_EDIT = "Your unsaved edit stays on this screen to copy.";
// Stop from Runs, on a run the server still holds: it ends by itself shortly.
export const RUNS_STOP_HELD = "The server is ending this run. Refresh Runs in a moment.";
export const STOP_RUN_YES = "Stop run";
export const STOP_RUN_NO = "Keep going";
export const STOPPING = "stopping — a step already under way finishes first, then the run ends";
export const STOP_FAILED = "Couldn't stop this run:";
// Resume of a run the server no longer holds and never parked (GET /runs `running`
// false, no end in its log).
export const RUN_CUT_OFF =
  "this run was cut off by a server restart and can't be picked up again. What it had reached is saved in Runs";
export const RUN_FAILED = "run failed";
// A failed run's error is the raw exception text (worker.py: `f"{type(exc).__name__}: {exc}"`),
// which can carry provider names and pieces of the request. It stays out of the
// sentence: a plain line says it failed (and where, when the server said), and
// the text sits behind a fold for whoever needs to report it. Drop the fold's
// caution when run_error carries a user-safe `message` (bugs.md item 19).
// A 429 (backend/auth/throttle.py, DEC-231, DEC-271): too many attempts. The
// server's one sentence never says whether the name exists, and neither may
// this. The wait can be caused by other people: some limits count by address,
// and every caller shares one address for now.
const waitText = (seconds) => {
  if (!(Number.isFinite(seconds) && seconds > 0)) return "a little";
  if (seconds >= 120) return `${Math.ceil(seconds / 60)} minutes`;
  const s = Math.ceil(seconds);
  return `${s} second${s === 1 ? "" : "s"}`;
};
export const loginThrottled = (seconds) => `Too many sign-in attempts. Wait ${waitText(seconds)}, then try again.`;
export const tooManyAttempts = (seconds) => `Too many attempts. Wait ${waitText(seconds)}, then try again.`;
// POST /runs refusals. The first is compared with the server's own sentence.
export const ACCOUNT_CLOSING = "This account is being deleted.";
export const demoLimited = (detail, seconds) => `${detail} You can start again in ${waitText(seconds)}.`;
export const RUN_FAILED_PLAIN = "You can start a new run.";
export const RUN_ERROR_DETAILS = "technical details";
export const RUN_ERROR_DETAILS_NOTE = "Raw error from the server — include it if you report the problem. It may name providers or quote part of a request.";
export const RUN_END_SAVED = "Everything up to that point is saved in Runs.";
// Under a run whose event stream dropped. The browser can't tell why: a network
// blip (the run goes on server-side) or a restart (it waits at its review, for
// Resume). Resume asks GET /runs which one, resumes only an `interrupted` run,
// and reconnects either way. A run lost before its first review has no saved
// log, so nothing can bring it back — hence "may".
export const STREAM_LOST = "lost the connection to this run — it may still be going. Resume reconnects to it";
// Replaces STREAM_LOST when the server refused the stream's ticket for too many
// tries (429, 30 a minute): the run is not lost, and Resume at once is refused.
export const streamRefused = (seconds) => `too many tries to reconnect to this run — wait ${waitText(seconds)}, then press Resume`;
// Replaces STREAM_LOST once an answer got a 404 (GATE_GONE). Resume never
// spends a run: registry.resume only picks the same run back up.
export const RUN_GONE = "the server restarted and dropped this run — Resume picks it back up at its review, without using another run";
// Resume refused by the server; its reason follows (409: another run of yours
// is active, or this one isn't waiting at a review any more).
export const RESUME_FAILED = "Couldn't resume this run:";
// Resuming a different run would replace the run on the Pipeline screen, and
// with it an edit of the CV that isn't saved. Resuming the same run keeps it.
export const RESUME_UNSAVED_EDIT =
  "Your edited CV on the Pipeline screen isn't saved. Save it at its review, or copy it and discard it there, before resuming a different run.";
// Runs: a run waiting at a review when the server restarted (GET /runs
// `interrupted`: parked at a gate, no worker holding it).
export const RUNS_INTERRUPTED = "interrupted";
export const RUNS_INTERRUPTED_HELP =
  "This run was waiting at a review when the server restarted. Resume picks it up there, on the Pipeline screen, without using another run.";
// A run with no end yet that the server still holds (running, or waiting at a
// review): after a reload or a new sign-in, this is the way back to it.
export const RUNS_OPEN_HELP =
  "This run hasn't ended. Open it on the Pipeline screen to follow it or answer its review — that uses no extra run.";
export const RUNS_OPEN = "Open on Pipeline";
// GET /runs `mine` is false on another account's run, which only the admin sees.
// (It is true for any admin's run: all admins share one account.)
export const RUNS_ADMIN_NOTE =
  "This run belongs to another account. Answering its review acts for that account, and gap answers are saved to its entries, not yours.";
export const RUNS_OTHER_TAG = "another account";
// GET /runs `lost`: charged, then cut off between reviews by a restart. Not
// resumable (/resume answers 409), so never shown with a Resume button.
export const RUNS_LOST = "cut off by a server restart";
// One row's outcome word, for Runs and Account. GET /runs summaries carry
// `outcome` ("done" | "stopped" | "error" | null while no end event is logged),
// `interrupted`, `lost` and `running` (a worker holds it now, DEC-291);
// `completed` is true only for run_done. A summary
// from a backend before `outcome` has no such key, and is read as before:
// completed or "stopped". tone: "ok" | "warn" | "bad".
export const RUNS_FAILED = "failed";
export const RUNS_UNFINISHED = "not finished"; // an older server: no `running`
export const RUNS_IN_PROGRESS = "in progress"; // working, or waiting at a review
export const RUNS_ENDED_UNEXPECTEDLY = "ended unexpectedly";
export function runOutcome(r) {
  if (r.interrupted) return { text: RUNS_INTERRUPTED, tone: "warn" };
  if (r.lost) return { text: RUNS_LOST, tone: "warn" };
  if (r.completed || r.outcome === "done") return { text: "complete", tone: "ok" };
  if (r.outcome === "error") return { text: RUNS_FAILED, tone: "bad" };
  if (r.outcome === null) {
    const text = r.running === true ? RUNS_IN_PROGRESS : r.running === false ? RUNS_ENDED_UNEXPECTEDLY : RUNS_UNFINISHED;
    return { text, tone: "warn" };
  }
  return { text: "stopped", tone: "bad" };
}
export const RUNS_TONE = { ok: "text-[#4ade80]", warn: "text-[#e8b44c]", bad: "text-[#f87171]" };

// The draft a stopped or failed run had reached. Nothing is saved on those
// endings unless the server says so (final.export).
export const FINAL_LABEL_EARLY = "last draft";
export const FINAL_ENDED_EARLY =
  "The run ended before it finished, so this draft wasn't saved. You can still copy or download it.";
// The same box once the run's CV has been deleted: the edit is the user's own
// typing, so it stays until they discard it, and they are told it does.
export const LOST_EDIT_ERASED_HELP =
  "The CV this run used was deleted. This edit was never saved and is kept only in this page: copy it now if you want it, or discard it.";
// Your own unsaved edit of the CV, kept when a stop or failure closed the final
// review under it (run_stopped / run_error clear the gate). It was never sent,
// so nothing on the server has it.
export const LOST_EDIT_HEADING = "your edited CV — not saved";
export const LOST_EDIT_HELP =
  "The run ended while you were editing, so these changes were never sent or saved. Copy them now if you want to keep them.";

// An unsaved edit whose review is not on screen (a Resume under way, or answered
// from elsewhere). It may or may not have reached the server: the wording says
// neither.
export const HELD_EDIT_HEADING = "your edited CV — kept in this page";
export const HELD_EDIT_DISCARD = "Discard";
export const HELD_EDIT_DISCARD_SURE = "Discard for good";
export const HELD_EDIT_HELP =
  "It goes back into the editor if that review reopens. If the review is already answered, copy it from here.";
// Your session ended (a dead token, a 401 anywhere) while an edit of the CV was
// unsaved. The edit was never sent and the token can't send it now. It is kept
// in this page's memory only: not on the server, not in browser storage, and
// gone on a reload (which asks first) or when a different account signs in.
// The sign-in screen says only that it is there (SALVAGED_SIGN_IN); the text is
// shown after the same account signs in again.
export const SALVAGED_SIGN_IN =
  "You had unsaved CV changes. Sign in again as the same account to get them back. Don't reload this page: they are kept only here.";
export const SALVAGED_HEADING = "your edited CV — not saved";
export const SALVAGED_HELP =
  "Your session ended while you were editing, so these changes were never sent. They are kept only in this page, not on the server or in your browser: copy them before you reload or close it. The review may need Resume, and you can paste this back in.";
// Another tab changed this browser's sign-in (AuthContext.follow).
export const SIGNED_OUT_ELSEWHERE = "Signed out in another tab.";
export const SIGNED_IN_ELSEWHERE =
  "Another tab signed in as someone else. Reload to continue as them, or sign in here.";
// The same while an unsaved CV edit is kept, which a reload would drop.
export const SIGNED_IN_ELSEWHERE_KEPT = "Another tab signed in as someone else. Sign in here.";
export const SALVAGED_DISMISS = "Dismiss";
export const SALVAGED_DISMISS_ALL = "Dismiss all";
export const salvagedNumber = (i, n) => `edit ${i + 1} of ${n}`;
export const FINAL_APPROVED = "approved at the final review — saved";
export const FINAL_APPROVED_EDITED = "approved with your edits — saved";
export const FINAL_NOT_APPROVED =
  "not approved — you rejected this draft and the revision limit was reached, so it was not saved. You can still copy or download it.";
export const FINAL_NOT_APPROVED_ERASED =
  "not approved — you rejected this draft and the revision limit was reached, so it was not saved.";
// The card's label for a finished run whose final review didn't approve the
// draft. close_run saves only an approved CV, so this one isn't the output.
export const FINAL_LABEL_NOT_APPROVED = "last draft (not approved)";
// Where the server kept an approved CV: utils/export.py writes <stem>.md and a
// plain-text <stem>.txt (Markdown stripped), both named in final.export.
// Deleting a run's saved CV (DELETE /runs/{id}/document, owner-checked, 204; the
// run summary's `saved` turns false). It removes the .md and .txt on the server
// only: the run's event trail, which holds the document text, stays — say so.
// Account's list of the caller's saved CVs (GET /runs rows with `saved: true`):
// download either file, or delete both. Same limit as Runs: the files go, the
// run's activity trail keeps its text (FINAL_DELETE_CONFIRM).
export const SAVED_CVS_HEADING = "Saved CVs on the server";
export const SAVED_CVS_HELP =
  "A CV you approved at the final review is kept here so you can download it again. Deleting one removes these files only — the run's activity trail in Runs still holds its text, unless you deleted the CV it was made from.";
export const SAVED_CV_EDITED = "your edits";
export const SAVED_CV_DRAFT = "writer's draft";
// GET /api/me/export (backend/routes/me.py): the caller's own data as one zip —
// account facts, their entries, CV files, run trails, saved CVs and their own
// audit lines; never a password, token or key. An admin gets only their own
// account's data.
export const EXPORT_HEADING = "Your data";
export const EXPORT_HELP =
  "Download everything this account owns as one .zip: your details, entries, CV files, run trails, saved CVs, agent memory and your activity log. It never contains your password or token.";
export const EXPORT_BUTTON = "Export my data";
export const EXPORT_BUSY = "preparing…";
// Deleting an account (backend DEC-402): immediate and permanent.
export const DELETE_ACCOUNT_HEADING = "Delete account";
export const DELETE_ACCOUNT_BUTTON = "Delete my account";
export const DELETE_ACCOUNT_WARNING =
  "This deletes your CVs, entries, runs, saved CVs, saved answers, agent memory, sign-in and token. It can't be undone. A run in progress is stopped. Export your data first if you want a copy.";
export const DELETE_ACCOUNT_LOSES_EDIT = "Your unsaved CV edit will be lost.";
export const DELETE_ACCOUNT_PASSWORD = "Type your password to confirm";
export const DELETE_ACCOUNT_TOKEN = "Paste your access token again to confirm";
export const DELETE_ACCOUNT_YES = "Delete for good";
export const DELETE_ACCOUNT_BUSY = "deleting… this can take a little while";
export const DELETE_ACCOUNT_NO_REPLY =
  "No answer from the server, and the account may still be being deleted. Wait a minute, then reload.";
export const ACCOUNT_DELETED = "Your account and its data were deleted.";
// The sign-in screen, when the page signed out before the delete was confirmed.
export const ACCOUNT_NOT_CONFIRMED =
  "You are signed out, and we couldn't confirm your account was deleted. Sign in again to check.";
export const adminDeleteConfirm = (name) =>
  `Delete ${name} and everything in it: CVs, entries, runs, saved CVs, agent memory, tokens and requests? A run in progress is stopped. It can't be undone. Type the account's name to confirm.`;
export const adminDeleted = (name) => `Deleted ${name} and its data.`;
export const ADMIN_DELETE_GONE = "That account was already deleted.";
export const ADMIN_DELETE_NO_REPLY = "No answer. The list was read again: if the account is gone, it was deleted.";
export const RUNS_GONE_CLOSED = "The run you had open was closed: an account was deleted.";
export const FOREIGN_RUN_GONE = "this run no longer exists";
export const FINAL_DELETE_SAVED = "Delete saved copy";
export const FINAL_DELETE_CONFIRM =
  "Delete the saved .md and .txt from the server? The run's activity trail keeps its text, and this page still shows it.";
// The same confirmation for an erased run, whose trail keeps no text.
export const FINAL_DELETE_CONFIRM_ERASED =
  "Delete the saved .md and .txt from the server? This run's CV text was erased, so the run can't give you this CV back. Download it first if you want it.";
export const FINAL_APPROVED_DELETED = "approved at the final review — saved copy deleted";
export const FINAL_DELETED = "The saved copy was deleted from the server. The text below comes from this run's trail.";
export const finalDeleteFailed = (why) => `Couldn't delete the saved copy: ${why}`;
export const finalSavedAs = (stem) => `saved on the server as ${stem} (.md and .txt)`;
// A server copy that wouldn't download. This page's own text is saved in its
// place, so the user still gets the CV, and is told which copy they got.
export const finalDownloadFallback = (why) =>
  `The server's copy didn't download (${why}), so this page's copy was saved instead.`;
export const finalDownloadRefused = (why) => `The server refused the download (${why}). Nothing was saved.`;
// An erased run has no page copy to fall back on.
export const finalDownloadFailed = (why) => `The download failed (${why}). Nothing was saved.`;

// Running out of runs. More come from an authenticated top-up
// (POST /auth/request-more → store.create_topup_request). Once approved, the
// runs are added to the caller's SAME account (approve_request, kind "topup"),
// so there's no new token and no new sign-in, for a token holder or a password
// account. Account re-reads /auth/me each time it opens, which is when approved
// runs show up.
// POST /runs answers 503 "No CV is configured on the server." when the server's
// own sample CV file is missing (backend/routes/runs.py, checked before any run
// is spent). Nothing is wrong with the user's account.
// A Start with no usable answer keeps its request id, so the same Start again is safe.
export const START_RETRY_SAFE =
  "Within 10 minutes, pressing Start again with the same job description and mode gives you that run if it did start. After that, or if the server restarted, check Runs first.";
export const START_SERVER_NO_CV =
  "The server has no CV set up to start this run, so nothing was started and no run was used. Tell an admin.";
export const NO_RUNS_LEFT = "No runs left — request more from Account.";
// Shown in place of the mode buttons to someone who can't start a live run.
export const DEMO_ONLY = "Demo mode: sample answers, no model calls. Live runs are limited to admins for now.";
export const NO_RUNS_HEADING = "no runs left on this account";
export const TOPUP_HELP =
  "Ask an admin for more runs. Once approved, they're added to this same account — no new token, no new sign-in.";
export const TOPUP_SENT =
  "Request sent. Once an admin approves it, the runs appear here — this page checks again each time you open it.";

// "Your CV": the PDF a run tailors. Wording follows the error table in
// frontend/design.md's "Your CV" addendum — never a generic "upload failed".
export const CV_NONE = "none yet";
export const CV_NEEDED = "Add your CV to start a run.";
export const CV_SAMPLE = "sample CV (not yours)";
// This server has no CV routes yet, so every run tailors the shared sample.
export const CV_UNAVAILABLE = "shared sample CV (not yours) — uploading your own isn't available on this server yet";
export const CV_READING = "reading your CV";
export const CV_CHECK_FAILED = "couldn't check which CV you have";
export const CV_PREVIEW_HEADING = "What we read";
export const CV_PREVIEW_HELP =
  "Check what was read before using this CV. If something is wrong, fix the PDF and upload it again.";
// POST /profile/cv says what the upload stored (`stored`, backend DEC-243):
// "pending" is new and unconfirmed; "current" and "kept" mean these exact bytes
// are already a confirmed CV (the response is that CV's own entry), so nothing
// was written and nothing may be deleted on Cancel — a replaced CV can still be
// what a paused run reads.
export const CV_STORED_CURRENT = "This is the CV you already use — nothing new was stored.";
export const CV_STORED_KEPT =
  "You uploaded this PDF before, so the saved copy is reused and nothing new was stored. Using it makes it your current CV; Cancel leaves it saved as it was.";
export const CV_DELETE_CONFIRM =
  "Delete your CV? Its text is also erased from your past runs. This can't be undone. Runs can't start until you add another.";
export const CV_DELETE_KEEPS_TAILORED = "Tailored CVs you saved stay until you delete them, and lines kept in agent memory until you delete your account.";
export const CV_DELETE_OPEN_RUNS = "Open Runs";
export const RUNS_ERASED_CLOSED = "The CV of the run you had open was deleted. Open it again to see what is left.";
// A run whose CV was deleted (`cv_erased_at`, backend DEC-401): it still lists, without the text.
export const CV_TEXT_ERASED = "This run's CV text was erased when the CV was deleted.";
export const CV_UPLOAD_GONE =
  "That upload is no longer on the server — it was cancelled, replaced or deleted. Upload the PDF again.";
// A lost reply to a confirm or a delete: it may or may not have happened.
export const CV_CONFIRM_NO_REPLY = "No answer from the server — this CV may already have been saved. Reload to check.";
export const CV_DELETE_NO_REPLY = "No answer from the server — your CV may not have been deleted.";

// Account: CVs still stored besides the current one.
export const OTHER_CVS_HEADING = "Other CVs on the server";
export const OTHER_CVS_HELP = "Older uploads, and one you never confirmed, stay until you delete them.";
export const OTHER_CVS_FAILED = "Couldn't list your other CVs.";
export const OTHER_CV_IN_USE = "That CV is the one in use now, so it wasn't deleted.";
export const CV_DELETE_NOT_CHECKED = "Couldn't check which CV is in use, so nothing was deleted. Try again.";
export const PENDING_CV_TAG = "uploaded, not in use yet";
export const PENDING_CV_USE = "Use this CV";
export const PENDING_DELETE_CONFIRM = "Delete this upload?";
export const OLDER_DELETE_CONFIRM = "Delete this older CV? Its text is also erased from your past runs. This can't be undone.";

export const CV_ERRORS = {
  tooLarge: "This PDF is larger than 5 MB.",
  notPdf: "This file isn't a PDF.",
  no_text: "This PDF has no selectable text. It looks scanned. Export it from your editor as a text PDF.",
  no_sections: "We couldn't find CV sections (Experience, Projects, Skills…) in this PDF.",
  too_many_pages: "Keep your CV to 4 pages or fewer.",
  unreachable: "Couldn't reach the server — nothing was uploaded.",
};

// Where a run's evidence comes from. Profile Search (agents/profile.py) and the
// CV Reader's links (agents/CV_Link.py) read the `profile` collection and drop
// other accounts' manual entries (learning/profile_store.py:foreign_entry_ids,
// DEC-179..181, since 2026-10-27), so a run sees the sample records plus the
// entries and checkpoint answers of the account that runs it — never another
// account's. The records are still the sample's for the most part, so nothing on
// screen may call the evidence "your profile". Change these strings if the
// scoping is removed or the sample records go.
export const EVIDENCE_SHARED = "sample profile + your own entries";
export const EVIDENCE_SHARED_HELP =
  "a run reads the shared sample records and whatever you added yourself; entries added by other accounts are left out";
export const FINAL_EVIDENCE_SHARED =
  "The records behind these changes come from a shared sample profile and from entries you added — not from a complete profile of your own. Check each change against what you've really done before approving.";

// Build Profile. Listing and editing are owner-scoped (backend/routes/profile.py
// visible_entries): a user sees and edits only their own entries, a foreign PUT
// is 403, the admin sees every account's. Since 2026-11-24 the evidence side is
// scoped the same way: runs (DEC-179..181) and /search for a non-admin (backend
// DEC-264) leave out other accounts' entries. The admin's search still finds
// everything. Change these if either scope is removed.
export const BUILD_PROFILE_HELP =
  "only you and an admin can see and edit your entries — and only your own runs and your own evidence search use them";
export const BUILD_PROFILE_HELP_ADMIN =
  "you see every account's entries (admin) — a run uses only its own account's entries, and your search finds all of them";
export const BUILD_PROFILE_SAVED = "Your saved entries";
export const BUILD_PROFILE_SAVED_ADMIN = "Saved entries, every account's (admin view)";
export const BUILD_PROFILE_SAVES_TO = "saves to: your entries — used by your runs and your search";
export const BUILD_PROFILE_COUNT = "your saved entries:";
export const BUILD_PROFILE_COUNT_ADMIN = "saved entries, every account:";
// A live run's gate-2 answers are saved to the run's account (save_gap_answers
// stamps `owner`, DEC-179), so they are listed here as "gap_answers". The entry
// form has no such section and PUT /entries rejects it, so they can't be edited
// on this screen. Demo-mode answers are never saved.
export const BUILD_PROFILE_GAP_NOTE =
  "Answers you give at the second checkpoint of a live run are saved to your entries and listed here as gap answers; they can't be edited on this screen.";
export const BUILD_PROFILE_GAP_TAG = "checkpoint answer — not editable here";
// A PUT on an entry that isn't the caller's: 403 "Not your entry". A user is
// shown only their own entries, so this takes a stale list.
export const BUILD_PROFILE_NOT_YOURS = "This entry isn't yours, so it wasn't changed.";
// Delete (DELETE /profile/entries/{id}, DEC-293): the entry and its search record.
export const ENTRY_DELETE = "delete";
export const ENTRY_DELETE_CONFIRM = "Delete this entry for good? Your runs and your search stop using it.";
export const ENTRY_DELETE_CONFIRM_OTHERS = "This entry isn't your account's. Delete it for good?";
export const ENTRY_DELETE_YES = "Delete";
export const ENTRY_DELETE_NO = "Keep";
// A save of an entry that was deleted while it was open in the form (404).
export const ENTRY_GONE_ON_SAVE = "This entry was deleted elsewhere. Saving again adds it as a new one.";
// The admin, saving someone else's: saving again would file their text under the admin.
export const ENTRY_GONE_OTHERS = "That entry was deleted by its owner, so your change wasn't saved.";

// Settings' "Model per agent" lists every key of config.MODEL_CONFIG, including
// ones that aren't graph nodes, so AGENT_TITLES (graph nodes only — it also
// builds the node list) can't name them all. Kept apart on purpose: adding these
// to AGENT_TITLES would draw boxes for agents that never run. The last four have
// no pipeline node (config.py: scratch and sandbox agents), hence "experiment".
// Keep in step with MODEL_CONFIG; an unlisted key falls back to its raw id.
export const MODEL_ROLE_TITLES = {
  supervisor: "Supervisor",
  document_plan: "Edit planner",
  query_refine: "Search rewriter (experiment)",
  rerank_critic: "Result reviewer (experiment)",
  rank_refiner: "Company ranking: refiner (experiment)",
  rank_verifier: "Company ranking: checker (experiment)",
};

// A failed run, read from run_error.node (the step that was in flight; null when
// the error came from outside a step — the Supervisor, a gate, building the graph).
export const RUN_FAILED_OUTSIDE_STEP = "failed outside any single step";
export const runFailedAt = (title) => `failed during ${title}`;

// The sign-in screen. POST /user/register answers "pending" for every acceptable
// name, free or taken, and a waiting account gets the same 401 as a wrong
// password (backend/routes/user_auth.py, DEC-267). So nothing here may say a
// name was accepted, an account was created, or why a sign-in failed.
export const SIGN_IN_APPROVAL_NOTE = "A new account can sign in only after an admin approves it.";
export const SIGN_UP_SENT =
  "Request sent. If the name is free, an admin will review it. Once it's approved, sign in with your name and password.";
// Approval refuses a name a token already holds (store.approve_request).
export const SIGN_UP_TOKEN_NOTE =
  "Already have an access token? Sign in with it instead — a new account can't take the same name.";
export const signUpNameHint = (charset, max) => `you sign in with this name · ${charset} · up to ${max} characters`;
export const signUpPasswordHint = (min) => `at least ${min} characters`;
export const nameTooLong = (max) => `the name must be ${max} characters or fewer`;
export const passwordTooShort = (min) => `the password must be at least ${min} characters`;
export const passwordTooLong = (max) => `the password must be ${max} characters or fewer`;
export const PASSWORDS_DIFFER = "the two passwords do not match";
export const WRONG_NAME_OR_PASSWORD = "Wrong name or password.";
export const TOKEN_REFUSED = "that token is not valid — check it with whoever issued it";
export const SIGN_IN_NOT_OFFERED = "this server doesn't offer that yet — the server-side account work is not deployed";
export const SIGN_IN_UNREACHABLE = "cannot reach the backend — is the bridge running on :8000?";

// Account → password. A token holder with no password may set the account's first
// one (owner, 2026-12-16: backend/owner_decisions.md C2); that ends nothing.
// A change needs the current one and ends the account's password sessions only
// (set_password deletes user_sessions / admin sessions); an access token keeps
// working.
export const PASSWORD_HEADING =
  "Change password — every password sign-in ends, this one included. An access token, if the account has one, keeps working.";
export const PASSWORD_ADMIN_TOKEN = "Signed in with the server's admin token: it has no password to change.";
export const PASSWORD_USE_SESSION = "This account has a password. Sign in with your name and password to change it.";
export const PASSWORD_UNAVAILABLE = "couldn't load the password settings";
export const sessionEnds = (when) => `this sign-in lasts until ${when}`;
export const SET_PASSWORD_HEADING = "Set a password";
export const setPasswordHelp = (name) =>
  `You can then sign in with the name ${name} and this password. Your access token keeps working.`;
export const passwordWasSet = (name) =>
  `Password set. You can now sign in as ${name} with it. Your token keeps working.`;
export const SET_PASSWORD_NO_REPLY =
  "No answer from the server, so the password may or may not have been set. If this page now says the account has one, try signing in with it.";

// Admin → requests (GET /auth/requests rows; the approve reply).
export const ADMIN_SUBTITLE = "review sign-up and run requests";
export const REQUEST_TOPUP_TAG = "more runs";
export const REQUEST_PASSWORD_TAG = "password sign-up";
export const sameNamePending = (n) =>
  `${n} other pending sign-up${n === 1 ? " uses" : "s use"} this name — approve only the one you can vouch for.`;
export const approvedPassword = (name) =>
  `Approved ${name}: they sign in with the name and password they chose. There is no token to hand over.`;
export const approvedTopup = (name, runs) =>
  `Runs added to ${name}${Number.isFinite(runs) ? ` — ${runs} remaining` : ""}.`;

// Another account's run, open on the admin's Pipeline screen. The gap questions
// come from the server and say "you", so the banner covers what can't be swapped.
// The server records an admin's open before it sends the run (DEC-400).
export const FOREIGN_RUN_BANNER =
  "This run belongs to another account. Opening it is recorded. Your answers and edits act for it. Where this screen or its questions say “you” or “your”, they mean that account.";
export const EVIDENCE_OTHERS = "sample profile + that account's own entries";
export const GAP_HELP_OTHERS =
  "These questions are about the account that owns this run. Answers you give are tidied up and saved to its entries, where it and an admin can read them. Leave a box blank unless you know the answer is true of that person.";
export const FINAL_CHANGES_HEADING_OTHERS = "What changed from their CV";
export const FINAL_NO_CHANGES_OTHERS = "No lines were changed — this is their CV as it was.";
export const FINAL_NOTHING_MATCHED_OTHERS =
  "None of the CV's lines matched a record in the profile, so the writer had no evidence to edit with. Expect the CV to come back mostly unchanged.";
export const FINAL_EVIDENCE_OTHERS =
  "The records behind these changes come from a shared sample profile and from that account's own entries — not from a complete profile of the person.";
export const FINAL_APPROVED_EDITED_OTHERS = "approved with edits — saved";
export const FINAL_NOT_APPROVED_OTHERS =
  "not approved — this draft was rejected and the revision limit was reached, so it was not saved. You can still copy or download it.";

export const FINAL_NOT_APPROVED_ERASED_OTHERS =
  "not approved — this draft was rejected and the revision limit was reached, so it was not saved.";

// Runs left (T5, T9).
export const runsLeftText = (n) => (n === null || n === undefined ? "no run limit" : `${n} run${n === 1 ? "" : "s"} left`);
export const CHECK_RUNS_AGAIN = "check again";
// "3 used of 5" for the admin's rows, from `runs_allowed` beside `runs_remaining`
// (owner decision C16; the server doesn't send it yet). null when the total is
// unknown: never guessed, and never passed to runsLeftText, which reads a null
// as "no run limit".
export const runsUsedText = (allowed, left) =>
  Number.isFinite(allowed) && Number.isFinite(left) && allowed >= left ? `${allowed - left} used of ${allowed}` : null;

// The admin console. The grant limit is the server's, read from
// GET /admin/summary `limits.max_grant_runs`; this is what it is today, used
// until the summary answers. The server's own refusal still wins.
export const MAX_GRANT = 50;
export const runsProblem = (text, max = MAX_GRANT) => {
  const n = Number(text);
  return Number.isInteger(n) && n >= 1 && n <= max ? null : `runs must be a whole number from 1 to ${max}`;
};
export const COUNTS_UNAVAILABLE = "couldn't load the counts:";
export const waitingBanner = (n) => `${n} request${n === 1 ? " is" : "s are"} waiting for you.`;

// A new token. The server keeps only a hash, so this is the one time it exists.
export const tokenIssuedFor = (name) => `new token for ${name}`;
export const SECRET_ONCE =
  "Shown once — copy it now and hand it over. It can't be retrieved later; if it is lost, reissue the token.";
export const SECRET_COPY_FAILED = "Couldn't copy. Select the token above and copy it by hand.";
export const SECRET_HIDE_CONFIRM = "Hide it for good? It can't be shown again.";
export const SECRET_HIDE = "Hide for good";
export const SECRET_LOGOUT = "A new token is still on screen and can't be shown again after you log out.";

// Requests.
export const rejectedRequest = (name) => `Rejected ${name}.`;
export const rejectConfirm = (r) =>
  `Reject ${r.identifier}'s ${r.kind === "topup" ? "request for more runs" : "sign-up"}? It can't be undone; they would have to ask again.${
    r.has_password ? " The password they chose is discarded." : ""
  }`;
export const APPROVE_CONTESTED =
  "Approve this one? Only one person can have this name: the others waiting for it can then no longer be approved.";
// Approval drops the request's "password sign-up" mark, so only the account can
// say how the person signs in: reissuing would delete a password they chose.
export const APPROVE_NO_REPLY =
  "No answer from the server, so this may or may not have gone through. Check the list (choose “all”). If it shows approved, look up the name in Accounts: with “password sign-in” there is nothing to hand over — don't reissue. Without it, a new sign-up needs its token reissued (Tokens) so you have one to give them.";
export const REJECT_NO_REPLY = "No answer from the server. Check the list before trying again.";

// Tokens. Revoking or reissuing ANY of an account's tokens deletes its password
// and every sign-in (backend/auth/store.py, DEC-269), and token rows don't say
// whether there is one — hence "if".
export const ISSUE_HELP =
  "Issue a token under a new name. For an account that already exists, use the Accounts tab.";
export const revokeConfirm = (name) =>
  `Revoke ${name}'s token? It stops working now. If the account has a password, the password and every sign-in end too. This can't be undone.`;
export const reissueConfirm = (name) =>
  `Replace ${name}'s token? The old one stops working now, and any password and sign-ins on the account end. The new token is shown once; hand it over.`;
export const revokedToken = (name) => `Revoked ${name}'s token.`;
export const PASSWORD_ENDED = "The account's password and sign-ins ended with it.";
export const REISSUE_PASSWORD_GONE =
  "This account had a password; it is gone. The person signs in with this token now, and can set a new password from Account.";
export const ISSUE_NO_REPLY =
  "No answer from the server: the token may have been created, and its value can't be fetched. Search for the name; if it is there, reissue it. Don't issue again before checking.";
export const REISSUE_NO_REPLY =
  "No answer from the server. Check the list: if the old token now shows revoked, reissue the newest one for that name to get a value you can hand over.";
export const REVOKE_NO_REPLY = "No answer from the server. Check the list before trying again.";

// Accounts.
export const HAS_PASSWORD_TAG = "password sign-in";
export const waitingRequests = (n) => `${n} run request${n === 1 ? "" : "s"} waiting`;
export const NO_LIVE_TOKEN = "no live token";
export const SEVERAL_LIVE = "Several live tokens: revoke the extra ones in Tokens before adding runs.";
export const grantConfirm = (name, runs) =>
  `Add ${runs || "…"} runs to ${name}? There is no way to take runs back from this page.`;
// Issuing moves the account's newest waiting run request to the new token and
// rejects any older ones (store.issue_token).
export const issueForConfirm = (name, hasPassword, waiting = 0) =>
  `Issue ${name} a new token with these runs? It is shown once.${
    hasPassword ? " Their password sign-in works again with it." : ""
  }${waiting > 0 ? " Their waiting run request stays (approving it adds more runs); any older ones are rejected." : ""}`;
export const ACCOUNT_ISSUE_NO_REPLY =
  "No answer from the server. Check this account's row: if it now has a live token, reissue that one (Tokens) to get a value you can hand over; if it still has none, issue again. Don't reissue an old revoked or expired one.";
export const REQUESTS_CHANGED = "This list and the waiting count differ — press Refresh.";
export const SECRET_IN_DOUBT = "A change to this token got no answer: check the list before handing this value over.";
export const lostTokens = (names) =>
  `An admin sign-in on this page ended while a new token was on screen for ${names.join(", ")}. It can't be shown again: reissue it in Tokens if you didn't copy it.`;
export const SECRET_BEFORE_PASSWORD =
  "A new token is still on the Admin page and can't be shown again after this signs you out. Copy it first, or press Change password again to go ahead.";
export const FINAL_DELETE_CONFIRM_OTHERS =
  "Delete another account's saved CV from the server? They can't get the files back. The run's activity trail keeps its text.";
export const FINAL_DELETE_CONFIRM_ERASED_OTHERS =
  "Delete another account's saved CV from the server? They can't get the files back, and that run's CV text was erased, so the run can't give it back either.";
export const grantedRuns = (name, left) => `Runs added to ${name} — ${runsLeftText(left)}.`;
export const topupStillOpen = (n) =>
  `Their ${n === 1 ? "run request is" : `${n} run requests are`} still waiting: approving would add runs again, so reject it if this covers it.`;
export const GRANT_NO_REPLY =
  "No answer from the server: the runs may already have been added. Check the balance before trying again.";

export const AUDIT_RUNS_HELP =
  "Runs that ended in an error, newest first. error_detail is the raw error text; it can name providers or quote part of a request.";
export const AUDIT_HELP =
  "Who did what, newest first. Times are UTC. Users appear as “account”; pick one by its account id.";
