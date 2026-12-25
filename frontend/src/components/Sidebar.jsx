import React, { useEffect, useState } from "react";
import { get } from "../api.js";

const NAV = [
  ["pipeline", "Pipeline"],
  ["kb", "Knowledge Base"],
  ["build", "Build Profile"],
  ["runs", "Runs"],
  ["account", "Account"],
  ["settings", "Settings"],
];

// waiting: requests waiting for the admin, shown as a badge on Admin.
export default function Sidebar({ view, onNavigate, isAdmin, waiting = 0 }) {
  const [health, setHealth] = useState(null);
  const nav = isAdmin ? [...NAV, ["admin", "Admin"]] : NAV;

  useEffect(() => {
    const check = () => get("/health").then(setHealth).catch(() => setHealth(null));
    check();
    const timer = setInterval(check, 15000);
    return () => clearInterval(timer);
  }, []);

  // Below md (768 px) this is a top bar: brand, then a row of tabs that scrolls
  // sideways (the status line is hidden). From md up it is the 13-rem column.
  return (
    <aside className="md:w-52 shrink-0 border-b md:border-b-0 md:border-r border-[#26282e] flex flex-col bg-[#0b0c0e]">
      <div className="px-4 py-3 md:py-5 border-b border-[#26282e]">
        <div className="text-[#d7d9de] font-semibold tracking-wide">AGENTIC</div>
        <div className="hidden md:block text-[11px] text-[#5c5f66] mt-0.5">cv · cover letter pipeline</div>
      </div>

      <nav className="flex md:block overflow-x-auto md:overflow-visible md:flex-1 md:py-3">
        {nav.map(([id, label]) => (
          <button
            key={id}
            onClick={() => onNavigate(id)}
            className={`shrink-0 whitespace-nowrap md:w-full text-left px-4 py-2 text-[13px] transition-colors border-b-2 md:border-b-0 md:border-l-2 ${
              view === id
                ? "text-[#d7d9de] bg-[#17191d] border-[#d7d9de]"
                : "text-[#85888f] hover:text-[#d7d9de] border-transparent"
            }`}
          >
            {label}
            {id === "admin" && waiting > 0 && (
              <span
                title={`${waiting} waiting`}
                className="ml-2 inline-block min-w-[1.25rem] px-1 rounded-full bg-[#e8b44c] text-center text-[10px] text-[#0b0c0e]"
              >
                {waiting}
              </span>
            )}
          </button>
        ))}
      </nav>

      <div className="hidden md:block px-4 py-3 border-t border-[#26282e] text-[11px]">
        <span className={`inline-block w-1.5 h-1.5 rounded-full mr-2 ${health ? "bg-[#4ade80]" : "bg-[#f87171]"}`} />
        <span className="text-[#85888f]">{health ? "backend connected" : "backend offline"}</span>
      </div>
    </aside>
  );
}
