import { useMemo, useState } from "react";
import type { RunSummary } from "../../api/types";
import { useWorkspace } from "../../hooks/useWorkspace";
import { relative } from "../../lib/format";
import { href, type Route } from "../../lib/route";
import { ACTIVE_PHASES, PHASE_LABEL, runTitle } from "../../lib/runModel";
import { Dot, Icon, PHASE_TONE, type IconName } from "../ui";

export function BrandMark({ size = 26 }: { size?: number }) {
  // An instrument-like mark: concentric measurement rings around a focal point.
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true">
      <defs>
        <linearGradient id="ri-g" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="var(--accent)" />
          <stop offset="1" stopColor="var(--signal)" />
        </linearGradient>
      </defs>
      <rect x="0.5" y="0.5" width="31" height="31" rx="8" fill="var(--surface-2)" stroke="var(--line-strong)" />
      <circle cx="16" cy="16" r="9" fill="none" stroke="url(#ri-g)" strokeWidth="1.4" strokeDasharray="2 2.2" />
      <circle cx="16" cy="16" r="5" fill="none" stroke="url(#ri-g)" strokeWidth="1.6" />
      <circle cx="16" cy="16" r="1.8" fill="url(#ri-g)" />
      <path d="M16 3.5v3M16 25.5v3M3.5 16h3M25.5 16h3" stroke="var(--ink-3)" strokeWidth="1.2" strokeLinecap="round" />
    </svg>
  );
}

function NavItem({ to, icon, label, active, badge }: { to: Route; icon: IconName; label: string; active: boolean; badge?: number }) {
  return (
    <a
      href={href(to)}
      aria-current={active ? "page" : undefined}
      className={`focus-ring flex items-center gap-2.5 rounded-md px-2.5 py-1.5 text-[13px] transition ${
        active ? "bg-surface-3 font-medium text-ink" : "text-ink-2 hover:bg-surface-2 hover:text-ink"
      }`}
    >
      <Icon name={icon} size={15} className={active ? "text-accent" : "text-ink-3"} />
      {label}
      {badge ? <span className="ml-auto rounded-full bg-warn px-1.5 text-[10.5px] font-semibold text-canvas tnum">{badge}</span> : null}
    </a>
  );
}

function RunItem({ run, selected }: { run: RunSummary; selected: boolean }) {
  return (
    <a
      href={href({ page: "run", id: run.id })}
      title={run.objective}
      aria-current={selected ? "page" : undefined}
      className={`focus-ring group block rounded-md px-2.5 py-2 transition ${selected ? "bg-surface-3" : "hover:bg-surface-2"}`}
    >
      <div className="flex items-start gap-2">
        <Dot tone={PHASE_TONE[run.phase]} pulse={run.phase === "running"} className="mt-[7px]" />
        <span className={`line-clamp-2 text-[12.5px] leading-snug ${selected ? "text-ink" : "text-ink-2 group-hover:text-ink"}`}>
          {run.parent_run_id && <span className="text-ink-3">↳ </span>}
          {runTitle(run.objective, 80)}
        </span>
      </div>
      <div className="mt-1 flex items-center gap-1.5 pl-3.5 text-[11px] text-ink-3">
        <span>{relative(run.created_at)}</span>
        <span aria-hidden="true">·</span>
        <span>{PHASE_LABEL[run.phase]}</span>
      </div>
    </a>
  );
}

function Section({ title, runs, selectedId, empty }: { title: string; runs: RunSummary[]; selectedId?: string; empty?: string }) {
  if (!runs.length && !empty) return null;
  return (
    <div className="mt-5">
      <h3 className="eyebrow mb-1.5 px-2.5">
        {title} {runs.length > 0 && <span className="text-ink-3/70">· {runs.length}</span>}
      </h3>
      {runs.length ? (
        <div className="space-y-0.5">
          {runs.map((r) => (
            <RunItem key={r.id} run={r} selected={r.id === selectedId} />
          ))}
        </div>
      ) : (
        <p className="px-2.5 text-xs text-ink-3">{empty}</p>
      )}
    </div>
  );
}

export function Sidebar({ route, onNavigate }: { route: Route; onNavigate?: () => void }) {
  const { runs, runsError, runsLoading, pending } = useWorkspace();
  const [query, setQuery] = useState("");
  const selectedId = route.page === "run" ? route.id : undefined;

  const { active, completed, other } = useMemo(() => {
    const q = query.trim().toLowerCase();
    const shown = q ? runs.filter((r) => r.objective.toLowerCase().includes(q)) : runs;
    return {
      active: shown.filter((r) => ACTIVE_PHASES.has(r.phase)),
      completed: shown.filter((r) => r.phase === "completed"),
      other: shown.filter((r) => r.phase === "failed" || r.phase === "cancelled"),
    };
  }, [runs, query]);

  return (
    <nav className="flex h-full flex-col" aria-label="Main" onClick={(e) => (e.target as HTMLElement).closest("a") && onNavigate?.()}>
      <div className="flex items-center gap-2.5 px-4 pt-4 pb-3">
        <BrandMark />
        <div className="leading-tight">
          <div className="text-[13.5px] font-semibold tracking-tight text-ink">Research Intelligence</div>
          <div className="eyebrow text-[9.5px]!">Autonomous agent</div>
        </div>
      </div>

      <div className="px-3">
        <a href={href({ page: "home" })} className="btn btn-primary focus-ring w-full">
          <Icon name="plus" size={15} /> New research
        </a>
      </div>

      <div className="mt-4 space-y-0.5 px-2">
        <NavItem to={{ page: "home" }} icon="home" label="Research home" active={route.page === "home"} />
        <NavItem to={{ page: "approvals" }} icon="shield" label="Approvals" active={route.page === "approvals"} badge={pending.length} />
        <NavItem to={{ page: "reports" }} icon="book" label="Reports" active={route.page === "reports"} />
        <NavItem to={{ page: "settings" }} icon="settings" label="Settings" active={route.page === "settings"} />
      </div>

      <div className="mt-5 px-3">
        <label className="relative block">
          <span className="sr-only">Search research history</span>
          <Icon name="search" size={14} className="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-ink-3" />
          <input className="input py-1.5! pl-8! text-[12.5px]!" placeholder="Search history" value={query} onChange={(e) => setQuery(e.target.value)} />
        </label>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-6">
        {runsError && <p className="mt-4 px-2.5 text-xs text-bad">{runsError}</p>}
        {runsLoading && <p className="mt-4 px-2.5 text-xs text-ink-3">Loading history…</p>}
        {!runsLoading && !runsError && runs.length === 0 && (
          <p className="mt-5 px-2.5 text-xs leading-relaxed text-ink-3">No research yet. Start one to see it here.</p>
        )}
        <Section title="Active" runs={active} selectedId={selectedId} />
        <Section title="Completed" runs={completed} selectedId={selectedId} />
        <Section title="Failed & cancelled" runs={other} selectedId={selectedId} />
        {query && !active.length && !completed.length && !other.length && (
          <p className="mt-5 px-2.5 text-xs text-ink-3">Nothing matches “{query}”.</p>
        )}
      </div>
    </nav>
  );
}
