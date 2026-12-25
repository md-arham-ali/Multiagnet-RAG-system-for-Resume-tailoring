import React, { useEffect, useState } from "react";
import { AuthProvider, useAuth, accountKey } from "./AuthContext.jsx";
import { CvProvider } from "./CvContext.jsx";
import Sidebar from "./components/Sidebar.jsx";
import Header from "./components/Header.jsx";
import LoginScreen from "./components/LoginScreen.jsx";
import BackendError from "./components/BackendError.jsx";
import ErrorBoundary from "./components/ErrorBoundary.jsx";
import PipelineView from "./components/PipelineView.jsx";
import KnowledgeBase from "./components/KnowledgeBase.jsx";
import BuildProfile from "./components/BuildProfile.jsx";
import RunsView from "./components/RunsView.jsx";
import SettingsView from "./components/SettingsView.jsx";
import Account from "./components/Account.jsx";
import AdminPanel from "./components/AdminPanel.jsx";
import SalvagedEdit from "./components/SalvagedEdit.jsx";
import { useAdminSummary, waitingCount } from "./useAdminSummary.js";

export default function App() {
  return (
    <AuthProvider>
      <Shell />
    </AuthProvider>
  );
}

// Every view stays mounted (hidden with CSS) so a live run keeps streaming
// while you browse the knowledge base or settings. Each is wrapped in its own
// ErrorBoundary so one bad render takes down one panel, not the whole app.
function Shell() {
  const { identity, ready, bootError, retry } = useAuth();
  const [view, setView] = useState("pipeline");
  // Runs' Resume → Pipeline, which holds the stream. A new object per click.
  const [resumeRequest, setResumeRequest] = useState(null);
  // Counts accounts the admin deleted: views holding another account's run drop it.
  const [deletedAccounts, setDeletedAccounts] = useState(0);
  const [deletedId, setDeletedId] = useState(null); // the latest one
  const resume = (id, mode, mine) => {
    setResumeRequest({ id, mode, mine });
    setView("pipeline");
  };
  // Signed out: the next account starts on Pipeline with nothing to resume. Both
  // live here, above the panels, so signing out doesn't unmount them.
  useEffect(() => {
    if (identity) return;
    setView("pipeline");
    setResumeRequest(null);
  }, [identity]);

  // Held here so the sidebar badge and the console's tiles are one set of counts.
  const counts = useAdminSummary(identity?.role === "admin");

  if (!ready) return <div className="h-screen bg-[#0b0c0e]" />;
  if (bootError) return <BackendError error={bootError} onRetry={retry} />;
  if (!identity) return <LoginScreen />;

  const isAdmin = identity.role === "admin";
  // A non-admin who somehow lands on the admin view falls back to Pipeline.
  const current = view === "admin" && !isAdmin ? "pipeline" : view;

  const panel = (id, node) => (
    <div className={current === id ? "" : "hidden"}>
      <ErrorBoundary name={id}>{node}</ErrorBoundary>
    </div>
  );

  // Keyed by who is signed in, so a different user never sees the last one's CV.
  return (
    <CvProvider key={accountKey(identity)}>
      <div className="flex flex-col md:flex-row h-screen overflow-hidden">
        <Sidebar view={current} onNavigate={setView} isAdmin={isAdmin} waiting={waitingCount(counts.summary)} />
        {/* min-h-0: stacked on a phone, this column must be able to shrink or
            main never scrolls. */}
        <div className="flex-1 flex flex-col min-w-0 min-h-0">
          <Header onNavigate={setView} />
          <main className="flex-1 overflow-y-auto">
            {/* Inside main so a long kept edit scrolls with the page. */}
            <SalvagedEdit />
            {panel("pipeline", <PipelineView resumeRequest={resumeRequest} active={current === "pipeline"} deletedAccounts={deletedAccounts} />)}
            {panel("kb", <KnowledgeBase active={current === "kb"} deletedAccounts={deletedAccounts} />)}
            {panel("build", <BuildProfile active={current === "build"} deletedAccounts={deletedAccounts} deletedId={deletedId} />)}
            {panel("runs", <RunsView active={current === "runs"} onResume={resume} deletedAccounts={deletedAccounts} />)}
            {panel("account", <Account active={current === "account"} onNavigate={setView} />)}
            {panel("settings", <SettingsView active={current === "settings"} />)}
            {isAdmin &&
              panel(
                "admin",
                <AdminPanel
                  active={current === "admin"}
                  summary={counts.summary}
                  summaryError={counts.error}
                  onChanged={counts.reload}
                  onAccountDeleted={(id) => {
                    setDeletedId(id);
                    setDeletedAccounts((n) => n + 1);
                  }}
                />
              )}
          </main>
        </div>
      </div>
    </CvProvider>
  );
}
