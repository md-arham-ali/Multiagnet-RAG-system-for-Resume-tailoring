// Who may start a live (paid) run: admins only for now (owner, 2026-12-16; the
// server enforces it, backend DEC-355). Kept in one place so that opening live
// runs to users again is one edit. Starting only: a live run someone already
// has can still be opened, answered, resumed and stopped.
export const canRunLive = (identity) => identity?.role === "admin";

// Whether the run allowance means anything to this account: a user (the admin has
// no limit) who can start the runs that spend it. Demo runs are free (backend
// DEC-299), so while live is admin only this is nobody; the counters come back
// by themselves when canRunLive lets users in.
export const countsRuns = (identity) => identity?.role !== "admin" && canRunLive(identity);

// Whether stopping this run loses a run somebody was charged: a live one that
// isn't the admin's own. `mine` false: another account's run.
export const stopCostsARun = (identity, mode, mine) =>
  mode === "live" && !(identity?.role === "admin" && mine !== false);
