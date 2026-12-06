import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { api } from "../api/client";
import type { Approval, RunSummary } from "../api/types";
import { ACTIVE_PHASES } from "../lib/runModel";
import { useLoad } from "./common";

/** App-wide data the shell and several pages share: every run, and the pending approvals. */
interface Workspace {
  runs: RunSummary[];
  runsError: string | null;
  runsLoading: boolean;
  pending: Approval[];
  /** Call after anything that changes runs or approvals (start, cancel, decide). */
  changed: () => void;
}

const Ctx = createContext<Workspace | null>(null);

export function WorkspaceProvider({ children, authKey }: { children: ReactNode; authKey: number }) {
  const [version, setVersion] = useState(0);
  const changed = useCallback(() => setVersion((v) => v + 1), []);
  const key = `${authKey}:${version}`;
  const [active, setActive] = useState(false);
  // Poll while anything is in flight, so statuses in the sidebar stay true without a page reload.
  const runs = useLoad(() => api.runs(), key, active ? 5000 : undefined);
  const nowActive = (runs.data ?? []).some((r) => ACTIVE_PHASES.has(r.phase));
  if (nowActive !== active) setActive(nowActive);
  const approvals = useLoad(() => api.approvals({ status: "pending" }), key, 8000);

  const value = useMemo<Workspace>(
    () => ({
      runs: [...(runs.data ?? [])].sort((a, b) => b.created_at.localeCompare(a.created_at)),
      runsError: runs.error,
      runsLoading: runs.loading && !runs.data,
      pending: approvals.data ?? [],
      changed,
    }),
    [runs.data, runs.error, runs.loading, approvals.data, changed],
  );

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useWorkspace(): Workspace {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error("useWorkspace outside WorkspaceProvider");
  return ctx;
}
