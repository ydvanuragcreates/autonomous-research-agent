import { useEffect, useState } from "react";
import { AUTH_REQUIRED, TOKEN_CHANGED } from "./api/client";
import { ApprovalsCenter } from "./components/approvals/ApprovalsCenter";
import { ResearchHome } from "./components/home/ResearchHome";
import { RunWorkspace } from "./components/run/RunWorkspace";
import { ReportsLibrary } from "./components/settings/ReportsLibrary";
import { SettingsPage } from "./components/settings/SettingsPage";
import { Sidebar } from "./components/shell/Sidebar";
import { AuthBanner, TopBar } from "./components/shell/TopBar";
import { WorkspaceProvider, useWorkspace } from "./hooks/useWorkspace";
import { useRoute, type Route } from "./lib/route";
import { runTitle } from "./lib/runModel";

function useAuthState(): { required: boolean; key: number } {
  const [required, setRequired] = useState(false);
  const [key, setKey] = useState(0);
  useEffect(() => {
    const onRequired = () => setRequired(true);
    const onChanged = () => {
      setRequired(false);
      setKey((k) => k + 1);
    };
    window.addEventListener(AUTH_REQUIRED, onRequired);
    window.addEventListener(TOKEN_CHANGED, onChanged);
    return () => {
      window.removeEventListener(AUTH_REQUIRED, onRequired);
      window.removeEventListener(TOKEN_CHANGED, onChanged);
    };
  }, []);
  return { required, key };
}

function pageTitle(route: Route, runs: { id: string; objective: string }[]): string {
  switch (route.page) {
    case "run": {
      const run = runs.find((r) => r.id === route.id);
      return run ? runTitle(run.objective, 120) : "Research run";
    }
    case "approvals":
      return "Approvals center";
    case "reports":
      return "Reports";
    case "settings":
      return "Settings";
    default:
      return "Research home";
  }
}

function Shell({ authRequired, authKey }: { authRequired: boolean; authKey: number }) {
  const route = useRoute();
  const { runs } = useWorkspace();
  const [navOpen, setNavOpen] = useState(false);
  const title = pageTitle(route, runs);

  useEffect(() => {
    document.title = route.page === "home" ? "Research Intelligence" : `${title} · Research Intelligence`;
  }, [route.page, title]);

  return (
    <div className="flex h-full">
      {/* Sidebar: fixed on large screens, a drawer on tablets. */}
      <aside className="hidden w-[272px] shrink-0 border-r border-line bg-surface lg:block">
        <Sidebar route={route} />
      </aside>
      {navOpen && (
        <div className="fixed inset-0 z-40 lg:hidden" role="dialog" aria-modal="true" aria-label="Navigation">
          <button className="absolute inset-0 bg-black/50" aria-label="Close navigation" onClick={() => setNavOpen(false)} />
          <aside className="animate-rise absolute inset-y-0 left-0 w-[284px] border-r border-line bg-surface shadow-2xl">
            <Sidebar route={route} onNavigate={() => setNavOpen(false)} />
          </aside>
        </div>
      )}

      <div className="flex min-w-0 flex-1 flex-col">
        <TopBar title={title} onMenu={() => setNavOpen(true)} authRequired={authRequired} />
        {authRequired && <AuthBanner />}
        <main className="grid-texture min-h-0 flex-1 overflow-y-auto">
          {route.page === "run" ? (
            <RunWorkspace key={`${route.id}:${authKey}`} runId={route.id} initialTab={route.tab} />
          ) : route.page === "approvals" ? (
            <ApprovalsCenter />
          ) : route.page === "reports" ? (
            <ReportsLibrary />
          ) : route.page === "settings" ? (
            <SettingsPage />
          ) : (
            <ResearchHome />
          )}
        </main>
      </div>
    </div>
  );
}

export default function App() {
  const auth = useAuthState();
  return (
    <WorkspaceProvider authKey={auth.key}>
      <Shell authRequired={auth.required} authKey={auth.key} />
    </WorkspaceProvider>
  );
}
