import React, { useCallback, useEffect, useRef, useState } from "react";
import { del, get, post } from "../api.js";
import { useCv } from "../CvContext.jsx";
import {
  CV_CONFIRM_NO_REPLY, CV_DELETE_NO_REPLY, CV_DELETE_OPEN_RUNS, CV_UPLOAD_GONE, CV_DELETE_KEEPS_TAILORED,
  OTHER_CVS_HEADING, OTHER_CVS_HELP, OTHER_CVS_FAILED, PENDING_CV_TAG, PENDING_CV_USE,
  PENDING_DELETE_CONFIRM, OLDER_DELETE_CONFIRM, OTHER_CV_IN_USE, CV_DELETE_NOT_CHECKED,
} from "../copy.js";

const small =
  "px-2 py-0.5 rounded border border-[#26282e] text-[11px] text-[#85888f] hover:text-[#d7d9de] hover:border-[#3a3d44] disabled:opacity-40";

const describe = (cv) =>
  [
    cv.filename,
    cv.pages == null ? null : `${cv.pages} page${cv.pages === 1 ? "" : "s"}`,
    cv.uploaded_at ? `uploaded ${cv.uploaded_at.slice(0, 10)}` : null,
  ].filter(Boolean).join(" · ");

// The CVs the server still holds besides the current one: an upload nobody
// confirmed (DEC-411) and the ones a newer CV replaced (DEC-410). Nothing is
// shown when there are none, or on a server without these routes.
export default function StoredCvs({ active, onOpenRuns }) {
  const {
    status, cv, reload: reloadCurrent, setCurrent, deletedCv, noteDeleted, revision, noteSettled,
  } = useCv();
  const [pending, setPending] = useState(null);
  const [older, setOlder] = useState([]);
  const [loadFailed, setLoadFailed] = useState(false);
  const [confirmId, setConfirmId] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [inUse, setInUse] = useState(false);
  const latest = useRef(0); // only the newest read may land

  const load = useCallback(async () => {
    const mine = ++latest.current;
    // An older server: 404, or 405 where the path only matches DELETE /{id}.
    const missing = (err) => err.status === 404 || err.status === 405;
    const skipMissing = (err) => {
      if (missing(err)) return null;
      throw err;
    };
    try {
      const [current, rest] = await Promise.all([
        get("/profile/cv?with_pending=1"),
        get("/profile/cv/older").catch(skipMissing),
      ]);
      if (mine !== latest.current) return;
      setPending(current?.pending || null);
      setOlder(rest?.cvs || []);
      setLoadFailed(false);
    } catch (err) {
      if (mine === latest.current) setLoadFailed(!missing(err));
    }
  }, []);

  useEffect(() => {
    if (active && status === "ready") load();
  }, [active, status, cv, revision, deletedCv, load]);

  const run = async (request) => {
    setBusy(true);
    setError(null);
    setInUse(false);
    try {
      await request();
    } finally {
      setBusy(false);
      setConfirmId(null);
    }
  };

  const use = (item) =>
    run(async () => {
      try {
        const res = await post(`/profile/cv/${encodeURIComponent(item.id)}/confirm`);
        setPending(null);
        setCurrent(res?.cv || item);
        noteSettled(item.id);
      } catch (err) {
        // 403: gone. 409: a newer upload replaced it (DEC-424), said in detail.
        if (err.status === 403 || err.status === 409) {
          setError(err.status === 403 ? CV_UPLOAD_GONE : err.detail);
          noteSettled(item.id); // a preview of it can't be confirmed either
        }
        else setError(err.status === 0 ? CV_CONFIRM_NO_REPLY : err.detail);
        reloadCurrent(); // its new `cv` object re-reads this list too
      }
    });

  // This list can be stale: what it offers may be the current CV by now.
  const currentNow = () => get("/profile/cv").then((r) => r?.cv || null, () => undefined);

  // A pending upload is cancelled, which erases nothing from any run. The server
  // answers 204 and keeps it if it was confirmed meanwhile.
  const removePending = (item) =>
    run(async () => {
      try {
        await del(`/profile/cv/${encodeURIComponent(item.id)}?pending_only=1`);
      } catch (err) {
        // 403: already gone.
        if (err.status !== 403) {
          setError(err.status === 0 ? CV_DELETE_NO_REPLY : err.detail);
          load();
          return;
        }
      }
      const now = await currentNow();
      if (now?.id === item.id) setError(OTHER_CV_IN_USE);
      if (now !== undefined) setCurrent(now);
      setPending(null);
      noteSettled(item.id);
      load();
    });

  // An older CV is deleted for good, and the other views drop its text.
  const removeOlder = (item) =>
    run(async () => {
      const before = await currentNow();
      // No answer, no delete: it can't be undone.
      if (before === undefined) {
        setError(CV_DELETE_NOT_CHECKED);
        return;
      }
      // Never the CV in use: it was uploaded again and confirmed elsewhere.
      if (before?.id === item.id) {
        setError(OTHER_CV_IN_USE);
        setCurrent(before);
        load();
        return;
      }
      try {
        // older_only: the server refuses if it is in use or waiting again.
        await del(`/profile/cv/${encodeURIComponent(item.id)}?older_only=1`);
      } catch (err) {
        // 403: already gone. No clear answer (not the server's own 503): look.
        let gone = err.status === 403;
        const unclear = err.status === 0 || (err.status >= 500 && err.status !== 503);
        // A 409 is either "a run uses it" or "in use again": the CV list tells.
        const now = unclear || err.status === 409
          ? await get("/profile/cv?with_pending=1").catch(() => null)
          : null;
        const back = !!now && (now.cv?.id === item.id || now.pending?.id === item.id);
        if (!gone && unclear && now && !back) {
          const rest = await get("/profile/cv/older").catch(() => null);
          gone = !!rest && !rest.cvs.some((c) => c.id === item.id);
        }
        if (!gone) {
          setError(err.status === 0 ? CV_DELETE_NO_REPLY : err.detail);
          setInUse(err.status === 409 && !!now && !back);
          if (now?.cv?.id === item.id) setCurrent(now.cv);
          load();
          return;
        }
      }
      setOlder((list) => list.filter((c) => c.id !== item.id));
      noteDeleted(item.id);
      load();
    });

  const rows = [
    ...(pending ? [{ item: pending, isPending: true }] : []),
    ...older.map((item) => ({ item, isPending: false })),
  ];
  if (status !== "ready" || (!rows.length && !error && !loadFailed)) return null;

  return (
    <div>
      <div className="text-[12px] text-[#85888f] mb-1">{OTHER_CVS_HEADING}</div>
      <div className="text-[11px] text-[#5c5f66] mb-2">{OTHER_CVS_HELP}</div>
      {rows.length > 0 && (
        <div className="border border-[#26282e] bg-[#131518] rounded">
          {rows.map(({ item, isPending }) => (
            <div key={item.id} className="px-3 py-2 text-[12px] border-b border-[#26282e] last:border-b-0">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                <span className="text-[#85888f] break-all">{describe(item)}</span>
                {isPending && <span className="text-[#e8b44c]">{PENDING_CV_TAG}</span>}
                <span className="flex-1" />
                {confirmId !== item.id && (
                  <span className="flex gap-1.5">
                    {isPending && (
                      <button disabled={busy} onClick={() => use(item)} className={small}>{PENDING_CV_USE}</button>
                    )}
                    <button disabled={busy} onClick={() => setConfirmId(item.id)} className={small}>Delete</button>
                  </span>
                )}
              </div>
              {confirmId === item.id && (
                <div className="flex flex-wrap items-center gap-3 mt-1.5">
                  <span className="text-[#e8b44c]">
                    {isPending ? PENDING_DELETE_CONFIRM : `${OLDER_DELETE_CONFIRM} ${CV_DELETE_KEEPS_TAILORED}`}
                  </span>
                  <button
                    disabled={busy}
                    onClick={() => (isPending ? removePending(item) : removeOlder(item))}
                    className="px-2 py-0.5 rounded border border-[#f87171]/40 text-[11px] text-[#f87171] hover:bg-[#f87171]/10 disabled:opacity-40"
                  >
                    {busy ? "deleting…" : "Delete"}
                  </button>
                  <button disabled={busy} onClick={() => setConfirmId(null)} className={small}>Keep</button>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
      {loadFailed && (
        <div className="text-[12px] text-[#f87171] mt-2">
          {OTHER_CVS_FAILED}{" "}
          <button onClick={load} className="underline text-[#85888f] hover:text-[#d7d9de]">retry</button>
        </div>
      )}
      {error && (
        <div className="text-[12px] text-[#f87171] mt-2">
          {error}
          {inUse && onOpenRuns && (
            <button onClick={onOpenRuns} className="ml-2 underline text-[#85888f] hover:text-[#d7d9de]">
              {CV_DELETE_OPEN_RUNS}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
