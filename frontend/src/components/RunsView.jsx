import React, { useEffect, useRef, useState } from "react";
import { get, post, del } from "../api.js";
import { useAuth } from "../AuthContext.jsx";
import { useCv } from "../CvContext.jsx";
import { stopCostsARun } from "../roles.js";
import { useFetch } from "../useFetch.js";
import RunLog from "./RunLog.jsx";
import FinalOutput, { extractFinalArtifacts } from "./FinalOutput.jsx";
import Failed from "./Failed.jsx";
import {
  RUNS_INTERRUPTED_HELP, RUNS_OPEN_HELP, RUNS_OPEN, RUNS_ADMIN_NOTE, RUNS_TONE, runOutcome, RUNS_OTHER_TAG,
  STOP_RUN, STOP_RUN_CONFIRM, STOP_RUN_NO_REFUND, STOP_RUN_OTHERS, STOP_RUN_YES, STOP_RUN_NO, STOP_FAILED, RUNS_STOP_HELD,
  RUNS_ERASED_CLOSED, RUNS_GONE_CLOSED,
} from "../copy.js";

// A saved log holding one of these belongs to a run that is over.
const END_EVENTS = ["run_done", "run_stopped", "run_error"];

// The audit trail — every run is saved event-by-event, including your
// gate decisions and feedback.
// onResume(id, mode, mine): hand an unfinished run to Pipeline, which resumes it if the
// server restarted and otherwise just reconnects.
export default function RunsView({ active, onResume, deletedAccounts = 0 }) {
  const { identity } = useAuth();
  const { data, error, reload } = useFetch("/runs", { active, once: false });
  const [openLog, setOpenLog] = useState(null);
  const [logError, setLogError] = useState(null);
  // Stop: the run id being confirmed, the one being stopped, and a failure's text.
  const [stopAsk, setStopAsk] = useState(null);
  const [stopBusy, setStopBusy] = useState(null);
  const [stopNote, setStopNote] = useState(null);
  const [erasedClosed, setErasedClosed] = useState(null); // why the open log was closed
  const { deletedCv } = useCv();

  // Only the newest read lands, and closing the log cancels a read in flight.
  const openSeq = useRef(0);
  const openRun = async (id) => {
    const seq = ++openSeq.current;
    setErasedClosed(null);
    setOpenLog(null);
    setLogError(null);
    try {
      const log = await get(`/runs/${id}/log`);
      if (seq === openSeq.current) setOpenLog(log);
    } catch (err) {
      if (seq === openSeq.current) setLogError({ id, error: err });
    }
  };

  // Ends a run with no screen of its own here (POST /runs/{id}/stop): one waiting
  // after a restart or lost, which needs no Resume first. "stopped": nothing held
  // it, so it has ended. "stopping": the server still holds it and will end it.
  // 409: it has already ended, or it is saving its approved CV. Each is followed
  // by a re-read of the list and of the run's log, which tell what happened.
  const stopRun = async (id) => {
    if (stopBusy) return;
    setStopBusy(id);
    setStopNote(null);
    try {
      const { status } = await post(`/runs/${id}/stop`);
      if (status === "stopping") setStopNote({ id, text: RUNS_STOP_HELD, soft: true });
    } catch (err) {
      if (err.status !== 409) setStopNote({ id, text: `${STOP_FAILED} ${err.detail || err.message}` });
    } finally {
      setStopBusy(null);
      setStopAsk(null);
    }
    reload();
    openRun(id);
  };

  // Removes the saved .md/.txt, then re-reads the list so `saved` flips and the
  // downloads disappear. 404 reads the same as "never saved" or "already gone"
  // (backend routes/runs.py), which is the state the user asked for.
  const deleteSaved = async (id) => {
    try {
      await del(`/runs/${id}/document`);
    } catch (err) {
      if (err.status !== 404) throw err;
    }
    reload();
  };

  // The open log holds the text of a CV that has since been deleted. Own run:
  // read it again. Another account's: close it, since reading it again would be
  // recorded as a read the admin never asked for (DEC-400). CV ids are content
  // hashes, so only an own run is matched by id.
  const rereadRef = useRef(null);
  const isForeign = (id) => data?.runs?.find((r) => r.id === id)?.mine === false;
  // Deleted in this tab: at once, not after the list comes back.
  useEffect(() => {
    if (!deletedCv || !openLog || openLog.cv?.id !== deletedCv.id || isForeign(openLog.id)) return;
    rereadRef.current = openLog.id;
    openRun(openLog.id);
  }, [deletedCv]); // eslint-disable-line react-hooks/exhaustive-deps
  // Deleted elsewhere: the list says so. Once per run.
  useEffect(() => {
    if (!openLog || openLog.cv_erased_at || rereadRef.current === openLog.id) return;
    if (!data?.runs?.some((r) => r.id === openLog.id && r.cv_erased_at)) return;
    if (isForeign(openLog.id)) {
      setOpenLog(null);
      setErasedClosed(RUNS_ERASED_CLOSED);
      return;
    }
    rereadRef.current = openLog.id;
    openRun(openLog.id);
  }, [data, openLog]); // eslint-disable-line react-hooks/exhaustive-deps

  // An account was deleted: an open log of another account's run may be its.
  useEffect(() => {
    if (!deletedAccounts) return;
    if (openLog && isForeign(openLog.id)) {
      setOpenLog(null);
      setErasedClosed(RUNS_GONE_CLOSED);
    }
    reload();
  }, [deletedAccounts]); // eslint-disable-line react-hooks/exhaustive-deps

  if (error)
    return (
      <div className="p-4 md:p-6 max-w-5xl">
        <Failed error={error} onRetry={reload} what="load runs" />
      </div>
    );
  if (!data) return <div className="p-6 text-[#5c5f66] text-[12px]">loading runs…</div>;

  const runs = data.runs || [];
  // The open run's summary row: `interrupted` lives there, not in its log.
  const openRow = openLog ? runs.find((r) => r.id === openLog.id) : null;
  // Waiting after a restart, or still held by the server (`outcome` null, not
  // `lost`, and not `running: false`; an older row has neither field).
  // The list is older than the log just read, so the log has the last word.
  const over = !!openLog?.events?.some((e) => END_EVENTS.includes(e.type));
  // `lost`: cut off by a restart with no review to return to; only Stop is left.
  const stoppable = !!openRow && !over && (openRow.lost || openRow.interrupted || openRow.outcome === null);
  const unfinished =
    !!openRow && !over && (openRow.interrupted || (openRow.outcome === null && !openRow.lost && openRow.running !== false));

  return (
    <div className="p-4 md:p-6 max-w-5xl space-y-4">
      <h1 className="text-[15px] text-[#d7d9de]">Runs</h1>

      <div className="border border-[#26282e] bg-[#131518] rounded">
        <div className="grid grid-cols-[64px_minmax(0,1fr)_96px] md:grid-cols-[80px_150px_70px_1fr_90px] gap-2 px-3 py-2 text-[11px] text-[#5c5f66] border-b border-[#26282e]">
          <span>id</span><span className="hidden md:block">started</span><span className="hidden md:block">mode</span><span>job description</span><span>outcome</span>
        </div>
        {runs.map((r) => (
          <button
            key={r.id}
            onClick={() => openRun(r.id)}
            className="w-full grid grid-cols-[64px_minmax(0,1fr)_96px] md:grid-cols-[80px_150px_70px_1fr_90px] gap-2 px-3 py-2 text-[12px] text-left hover:bg-[#17191d]"
          >
            <span className="text-[#85888f]">{r.id}</span>
            <span className="hidden md:block text-[#85888f]">{r.started?.slice(0, 16).replace("T", " ")}</span>
            <span className="hidden md:block text-[#85888f]">{r.mode}</span>
            {/* On a phone the tag takes its own line, or it hides the job. */}
            <span className="min-w-0 flex flex-col md:flex-row md:gap-2 text-[#d7d9de]">
              {r.mine === false && <span className="shrink-0 text-[#e8b44c]">{RUNS_OTHER_TAG}</span>}
              <span className="min-w-0 truncate">
                {r.job_description}
                {r.cv?.filename && <span className="text-[#5c5f66]"> · {r.cv.filename}</span>}
              </span>
            </span>
            <span className={RUNS_TONE[runOutcome(r).tone]}>{runOutcome(r).text}</span>
          </button>
        ))}
        {runs.length === 0 && (
          <div className="px-3 py-4 text-[12px] text-[#5c5f66]">no runs yet — start one from Pipeline</div>
        )}
      </div>

      {erasedClosed && <div className="text-[12px] text-[#85888f]">{erasedClosed}</div>}

      {logError && (
        <Failed
          error={logError.error}
          onRetry={() => openRun(logError.id)}
          what={`open run ${logError.id}`}
        />
      )}

      {openLog && (
        <div className="space-y-4">
          {/* Not a button inside the row: the row is one already. */}
          {unfinished && onResume && (
            <div className="flex items-center gap-3 border border-[#e8b44c]/40 bg-[#131518] rounded p-3">
              <span className="text-[12px] text-[#e8b44c] flex-1">
                {openRow.interrupted ? RUNS_INTERRUPTED_HELP : RUNS_OPEN_HELP}
                {openRow.mine === false && (
                  <span className="block text-[#85888f] mt-1">{RUNS_ADMIN_NOTE}</span>
                )}
              </span>
              <button
                onClick={() => onResume(openRow.id, openRow.mode, openRow.mine)}
                className="px-3 py-1 rounded border border-[#6ca0f5]/40 text-[#6ca0f5] text-[12px] hover:bg-[#6ca0f5]/10 shrink-0"
              >
                {openRow.interrupted ? "Resume" : RUNS_OPEN}
              </button>
            </div>
          )}
          {stoppable && (
            <div className="flex flex-wrap items-center gap-3 text-[12px]">
              {stopAsk === openRow.id ? (
                <>
                  <span className="text-[#e8b44c]">
                    {[STOP_RUN_CONFIRM, openRow.mine === false && STOP_RUN_OTHERS,
                      stopCostsARun(identity, openRow.mode, openRow.mine) && STOP_RUN_NO_REFUND].filter(Boolean).join(" ")}
                  </span>
                  <button
                    onClick={() => stopRun(openRow.id)}
                    disabled={!!stopBusy}
                    className="px-3 py-1 rounded border border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10 disabled:opacity-40"
                  >
                    {stopBusy ? "stopping…" : STOP_RUN_YES}
                  </button>
                  <button
                    onClick={() => setStopAsk(null)}
                    disabled={!!stopBusy}
                    className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] hover:text-[#d7d9de] disabled:opacity-40"
                  >
                    {STOP_RUN_NO}
                  </button>
                </>
              ) : (
                <button
                  onClick={() => setStopAsk(openRow.id)}
                  className="px-3 py-1 rounded border border-[#26282e] text-[#85888f] hover:text-[#f87171]"
                >
                  {STOP_RUN}
                </button>
              )}
              {stopNote && stopNote.id === openRow.id && (
                <span className={stopNote.soft ? "text-[#e8b44c]" : "text-[#f87171]"}>{stopNote.text}</span>
              )}
            </div>
          )}
          <FinalOutput
            {...extractFinalArtifacts(openLog.events)}
            runId={openLog.id}
            foreign={openRow?.mine === false}
            erased={!!(openLog.cv_erased_at || openRow?.cv_erased_at)}
            saved={openRow ? !!openRow.saved : undefined}
            onDeleteSaved={openRow ? () => deleteSaved(openLog.id) : undefined}
          />

          <div className="flex justify-between items-center mb-2">
            <span className="text-[12px] text-[#85888f]">run {openLog.id} — full event trail</span>
            <button onClick={() => { openSeq.current++; setOpenLog(null); }} className="text-[11px] text-[#5c5f66] hover:text-[#d7d9de]">
              close ✕
            </button>
          </div>
          <RunLog events={openLog.events} foreign={openRow?.mine === false} />
        </div>
      )}
    </div>
  );
}
