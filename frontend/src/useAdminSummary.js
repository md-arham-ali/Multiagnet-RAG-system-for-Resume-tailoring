import { useCallback, useEffect, useRef, useState } from "react";
import { get } from "./api.js";

// The console's counts, for its tiles and the sidebar badge. Admin only: a
// user's call would be a 403, which the server writes to its audit log. Polled
// no faster than once a minute; reload() after a change brings it up to date.
const POLL_MS = 60000;

export function useAdminSummary(enabled) {
  const [summary, setSummary] = useState(null);
  const [error, setError] = useState(null);
  const seq = useRef(0);

  const reload = useCallback(() => {
    if (!enabled) return;
    const mine = ++seq.current;
    get("/admin/summary")
      .then((next) => {
        if (seq.current !== mine) return;
        setSummary(next);
        setError(null);
      })
      .catch((err) => {
        if (seq.current === mine) setError(err); // the last counts stay up
      });
  }, [enabled]);

  useEffect(() => {
    if (!enabled) {
      seq.current += 1;
      setSummary(null);
      setError(null);
      return;
    }
    reload();
    const timer = setInterval(reload, POLL_MS);
    return () => clearInterval(timer);
  }, [enabled, reload]);

  return { summary, error, reload };
}

// Sign-ups and top-ups waiting for the admin; 0 while unknown.
export const waitingCount = (summary) =>
  (summary?.requests?.pending_signup || 0) + (summary?.requests?.pending_topup || 0);
