import { useCallback, useEffect, useRef, useState } from "react";

const EMPTY = { rows: null, total: null, next: null, error: null, loading: false };

// The server's largest page; a reload asks for as many rows as are on screen.
const PAGE = 50;
const MOST = 200;

// A server-filtered list, loaded a page at a time. fetchPage(cursor, limit)
// resolves to {rows, total, next}. `key` names the filters: when it changes the list starts
// again from the first page, because a cursor only means something under the
// filters it was made with. It reloads each time it becomes active. A reply that
// arrives after a newer request is dropped.
export function usePaged(fetchPage, key, active) {
  const [state, setState] = useState(EMPTY);
  const seq = useRef(0);
  const fetchRef = useRef(fetchPage);
  fetchRef.current = fetchPage;
  const shown = useRef(0); // rows on screen, so a reload keeps the loaded pages
  shown.current = state.rows?.length || 0;
  const failed = useRef(undefined); // the cursor of the load that failed

  const load = useCallback((cursor) => {
    const mine = ++seq.current;
    setState((s) => ({ ...s, loading: true, error: null }));
    const limit = cursor ? PAGE : Math.min(MOST, Math.max(PAGE, shown.current));
    fetchRef.current(cursor, limit)
      .then((page) => {
        if (seq.current !== mine) return;
        setState((s) => ({
          rows: cursor && s.rows ? [...s.rows, ...page.rows] : page.rows,
          total: page.total ?? null,
          next: page.next || null,
          error: null,
          loading: false,
        }));
      })
      .catch((error) => {
        if (seq.current !== mine) return;
        failed.current = cursor;
        setState((s) => ({ ...s, error, loading: false }));
      });
  }, []);

  // Declared before the loading effect: old rows go before the new load starts.
  useEffect(() => {
    seq.current += 1;
    shown.current = 0;
    setState(EMPTY);
  }, [key]);

  useEffect(() => {
    if (active) load();
  }, [key, active, load]);

  return {
    ...state,
    reload: () => load(),
    retry: () => load(failed.current),
    more: () => {
      if (state.next && !state.loading) load(state.next);
    },
  };
}
