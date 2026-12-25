import { useEffect, useRef } from "react";

// The edits of a CV that are in this page and not saved. GateScreen holds the one
// being typed at the final review; Pipeline holds those whose review is not on
// screen (a Resume under way, a run that ended mid-edit, a review answered from
// elsewhere). The logout item and "new run" read this before throwing them away;
// the browser's leave-page prompt can't catch those, because it fires only on a
// reload or a closed tab. Module scope, like api.js's token: readers only need it
// at the moment of a click, so nothing re-renders on it. One entry per holder, so
// one releasing its text leaves the others'.
const held = new Map();

export function hasUnsavedEdit() {
  return held.size > 0;
}

export function unsavedEditTexts() {
  return [...held.values()].flat();
}

// Holds `value` (a text, or a list of them) while it is neither null nor empty,
// and asks before a reload or a closed tab drops it.
export function useUnsavedEdit(value) {
  const holding = value != null && value.length > 0;
  const key = useRef({});
  useEffect(() => {
    if (!holding) return;
    const warn = (e) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [holding]);
  useEffect(() => {
    if (!holding) return;
    const mine = key.current;
    held.set(mine, value);
    return () => {
      held.delete(mine);
    };
  }, [holding, value]);
}
