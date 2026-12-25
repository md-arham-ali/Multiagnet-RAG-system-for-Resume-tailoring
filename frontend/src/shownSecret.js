import { useEffect } from "react";

// New tokens still on screen, which can't be shown again. Kept apart from
// unsavedEdit.js on purpose: that slot is an unsaved CV edit, which a dead
// session copies to the sign-in screen, and a token must never go there. Only
// NAMES are held here, never a token's value.
let held = []; // whose new token is on screen now
let lost = []; // whose was on screen when a sign-in ended under it
let batch = 0; // changes whenever what is held changes

export const hasShownSecret = () => held.length > 0;
// Names this set of shown tokens, so a warning given for one set isn't taken as
// given for the next. 0 when nothing is held.
export const shownBatch = () => (held.length ? batch : 0);

// A forced sign-out is about to unmount the console and the tokens with it.
export const keepLostNames = () => {
  lost = [...new Set([...lost, ...held])];
};

// Kept until the notice is closed: a console that mounts hidden and goes away
// again must not use it up.
export const peekLostNames = () => lost;
export const clearLostNames = () => {
  lost = [];
};

// Logging out (Header), changing the password (Account) and leaving or reloading
// the page ask first while anything is held.
export function useShownSecret(names) {
  const key = names.join("\n");
  useEffect(() => {
    if (!key) return;
    held = key.split("\n");
    batch += 1;
    const warn = (e) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => {
      held = [];
      window.removeEventListener("beforeunload", warn);
    };
  }, [key]);
}
