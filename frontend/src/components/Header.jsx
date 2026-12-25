import React, { useState } from "react";
import { useAuth } from "../AuthContext.jsx";
import { hasUnsavedEdit } from "../unsavedEdit.js";
import { hasShownSecret } from "../shownSecret.js";
import { UNSAVED_EDIT_LOGOUT, SECRET_LOGOUT } from "../copy.js";
import { countsRuns } from "../roles.js";
import Menu from "./Menu.jsx";

const itemClass =
  "w-full text-left px-3 py-1.5 text-[12px] text-[#85888f] hover:text-[#d7d9de] hover:bg-[#17191d]";

// Logging out unmounts the whole app, final review included, and the browser's
// leave-page prompt doesn't fire for that. So an unsaved CV edit gets an inline
// confirm first — also one kept from an ended session (`kept`), which a
// deliberate sign-out throws away. Its state lives here, inside the menu, so it
// resets whenever the menu closes.
function LogoutItem({ close, logout, kept }) {
  const [confirming, setConfirming] = useState(false);
  if (confirming)
    return (
      <div className="px-3 py-1.5 text-[12px]">
        {(hasUnsavedEdit() || kept) && <div className="text-[#e8b44c] mb-1.5">{UNSAVED_EDIT_LOGOUT}</div>}
        {hasShownSecret() && <div className="text-[#e8b44c] mb-1.5">{SECRET_LOGOUT}</div>}
        <div className="flex gap-1.5">
          <button
            onClick={() => {
              close();
              logout();
            }}
            className="px-2 py-0.5 rounded border border-[#f87171]/40 text-[#f87171] hover:bg-[#f87171]/10"
          >
            Log out anyway
          </button>
          <button
            onClick={close}
            className="px-2 py-0.5 rounded border border-[#26282e] text-[#85888f] hover:text-[#d7d9de]"
          >
            Stay
          </button>
        </div>
      </div>
    );
  return (
    <button
      role="menuitem"
      onClick={() => {
        if (hasUnsavedEdit() || kept || hasShownSecret()) return setConfirming(true);
        close();
        logout();
      }}
      className={itemClass}
    >
      Log out
    </button>
  );
}

// Home, then who you are and how many runs you have left. Always visible.
export default function Header({ onNavigate }) {
  const { identity, logout, salvagedEdits } = useAuth();
  if (!identity) return null;

  const left = identity.runs_remaining;
  const admin = identity.role === "admin";
  const showCounter = countsRuns(identity) && left != null;
  const tone =
    left === 0 ? "text-[#f87171]" : left === 1 ? "text-[#e8b44c]" : "text-[#85888f]";

  return (
    <header className="h-11 shrink-0 border-b border-[#26282e] bg-[#0b0c0e] flex items-center justify-between gap-3 px-4 md:px-6">
      {/* The same button in the same place on every view. */}
      <button
        onClick={() => onNavigate("pipeline")}
        className="shrink-0 text-[12px] text-[#85888f] hover:text-[#d7d9de]"
      >
        <span aria-hidden="true">⌂ </span>Home
      </button>
      <Menu
        label={
          <span className="flex items-center gap-1.5">
            {/* Sign-in light: green for a user, blue for the admin. A ring, so
                it doesn't read as the sidebar's backend-status dot; the role in
                words beside it says the same without colour. */}
            <span
              aria-hidden="true"
              title={admin ? "signed in as admin" : "signed in"}
              className={`w-2.5 h-2.5 shrink-0 rounded-full border-2 ${admin ? "border-[#6ca0f5]" : "border-[#4ade80]"}`}
            />
            <span className="max-w-[45vw] truncate">{identity.identifier}</span>
            <span className="text-[#5c5f66]">· {identity.role}</span>
          </span>
        }
      >
        {(close) => (
          <>
            <div className="px-3 py-1.5 text-[12px] border-b border-[#26282e]">
              <div className="text-[#5c5f66]">signed in as</div>
              <div className="text-[#d7d9de] break-words">{identity.identifier}</div>
              <div className="text-[#5c5f66]">{identity.role}</div>
            </div>
            {showCounter && (
              <div className="px-3 py-1.5 text-[12px] border-b border-[#26282e]">
                <span className="text-[#5c5f66]">runs remaining </span>
                <span className={tone}>{left === 0 ? "none" : left}</span>
              </div>
            )}
            <button
              role="menuitem"
              onClick={() => {
                close();
                onNavigate("account");
              }}
              className={itemClass}
            >
              Account
            </button>
            <LogoutItem close={close} logout={logout} kept={salvagedEdits != null} />
          </>
        )}
      </Menu>
    </header>
  );
}
