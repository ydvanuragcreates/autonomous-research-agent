// Derived views of a run. Everything here is computed from what the backend returned (run detail + events);
// nothing is estimated or simulated. A task is "running" only when its task_started event has arrived and its
// task_completed event has not.
import type { Phase, PlanTask, RunEvent } from "../api/types";

export type TaskState = "pending" | "running" | "completed" | "failed" | "blocked";

export interface TaskTiming {
  startedAt?: string;
  finishedAt?: string;
  starts: number;
}

export interface TaskView {
  task: PlanTask;
  number: number;
  label: string;
  state: TaskState;
  timing: TaskTiming;
  durationMs?: number;
}

export const ACTIVE_PHASES: ReadonlySet<Phase> = new Set(["queued", "running", "awaiting_input"]);

export const WORKFLOW_NODE: Record<PlanTask["kind"], { name: string; description: string }> = {
  discover: { name: "Discovery", description: "Finds which companies, products or items the question is about." },
  research: { name: "Research", description: "Searches the web, reads pages and extracts facts with quotes." },
  analyze: { name: "Analysis", description: "Compares and reasons over facts already gathered; no new searching." },
};

/** Start and finish times per task, from the event stream. A retried task keeps its latest attempt. */
export function taskTimings(events: RunEvent[]): Map<string, TaskTiming> {
  const timings = new Map<string, TaskTiming>();
  for (const e of events) {
    const id = typeof e.data.task_id === "string" ? e.data.task_id : null;
    if (!id) continue;
    const t = timings.get(id) ?? { starts: 0 };
    if (e.type === "task_started") {
      t.startedAt = e.ts;
      t.finishedAt = undefined;
      t.starts += 1;
    } else if (e.type === "task_completed") {
      t.finishedAt = e.ts;
    }
    timings.set(id, t);
  }
  return timings;
}

export function taskState(task: PlanTask, timing: TaskTiming | undefined, runActive: boolean): TaskState {
  if (task.status === "done") return "completed";
  if (task.status === "failed") return "failed";
  if (task.status === "blocked") return "blocked";
  if (runActive && timing?.startedAt && !timing.finishedAt) return "running";
  return "pending";
}

/** Tasks in plan order with stable, human numbering ("Task 3 · Research Globex pricing"). */
export function taskViews(tasks: PlanTask[], events: RunEvent[], phase: Phase): TaskView[] {
  const timings = taskTimings(events);
  const active = ACTIVE_PHASES.has(phase);
  const ordered = [...tasks].sort((a, b) => a.round - b.round);
  return ordered.map((task, i) => {
    const timing = timings.get(task.id) ?? { starts: 0 };
    const state = taskState(task, timing, active);
    const durationMs =
      timing.startedAt && timing.finishedAt
        ? new Date(timing.finishedAt).getTime() - new Date(timing.startedAt).getTime()
        : undefined;
    return { task, number: i + 1, label: `Task ${i + 1} · ${task.title}`, state, timing, durationMs };
  });
}

export function taskLabels(views: TaskView[]): Map<string, string> {
  return new Map(views.map((v) => [v.task.id, v.label]));
}

export function elapsedMs(createdAt: string, finishedAt: string | null, now: number): number {
  const end = finishedAt ? new Date(finishedAt).getTime() : now;
  return Math.max(0, end - new Date(createdAt).getTime());
}

export type Risk = "low" | "medium" | "high";

export function riskOf(permission: string): Risk {
  if (permission === "destructive") return "high";
  if (permission === "write") return "medium";
  return "low";
}

/** The run's title: the objective's first line, trimmed for lists. */
export function runTitle(objective: string, max = 90): string {
  const first = objective.split("\n")[0]!.trim();
  return first.length > max ? `${first.slice(0, max - 1)}…` : first;
}

export const PHASE_LABEL: Record<Phase, string> = {
  queued: "Queued",
  running: "Running",
  awaiting_input: "Needs you",
  completed: "Completed",
  failed: "Failed",
  cancelled: "Cancelled",
};

/** Plain-language reason a run stopped, from the backend's stop_reason. */
export function stopReasonText(reason: string | null): string | null {
  if (!reason) return null;
  return reason.replace(/_/g, " ");
}
