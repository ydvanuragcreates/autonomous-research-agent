import type { Phase, RunEvent } from "../../api/types";
import { ACTIVE_PHASES } from "../../lib/runModel";
import { Icon, Tooltip } from "../ui";

// The workflow's stages, and the event that proves each was reached. Nothing is inferred from elapsed time.
const STAGES = [
  { key: "understand", label: "Understand", reached: ["task_spec"], help: "Reads the objective: what subjects, which facts, any requested action." },
  { key: "plan", label: "Plan", reached: ["plan_created"], help: "Splits the objective into research tasks with dependencies." },
  { key: "research", label: "Research", reached: ["task_started"], help: "Searches the web, reads pages, extracts facts with quotes and verifies them." },
  { key: "evaluate", label: "Evaluate", reached: ["evaluation"], help: "Checks coverage and gaps; may plan another round." },
  { key: "report", label: "Report", reached: ["report_ready"], help: "Writes the cited report from verified facts only." },
  { key: "act", label: "Act", reached: ["actions_proposed", "actions_not_proposed", "actions_unavailable"], help: "Proposes requested actions (e.g. saving a file). Each waits for your approval." },
] as const;

export function StageTracker({ events, phase, wantsAction }: { events: RunEvent[]; phase: Phase; wantsAction: boolean }) {
  const seen = new Set(events.map((e) => e.type));
  const stages = STAGES.filter((s) => s.key !== "act" || wantsAction || s.reached.some((t) => seen.has(t)));
  const reached = stages.map((s) => s.reached.some((t) => seen.has(t)));
  const lastReached = reached.lastIndexOf(true);
  const active = ACTIVE_PHASES.has(phase) && phase !== "awaiting_input";
  const finished = phase === "completed";

  return (
    <ol className="flex items-center gap-1 overflow-x-auto" aria-label="Workflow progress">
      {stages.map((s, i) => {
        const isCurrent = active && i === lastReached;
        const isDone = reached[i] && (!isCurrent || finished);
        return (
          <li key={s.key} className="flex min-w-0 flex-1 items-center gap-1">
            <Tooltip content={s.help}>
              <span
                tabIndex={0}
                className={`focus-ring flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11.5px] whitespace-nowrap transition ${
                  isCurrent
                    ? "border-run/50 bg-run-soft text-run"
                    : isDone
                      ? "border-line bg-surface-2 text-ink"
                      : "border-dashed border-line text-ink-3"
                }`}
              >
                {isCurrent ? (
                  <span className="h-2 w-2 animate-ping-soft rounded-full bg-run text-run" />
                ) : isDone ? (
                  <Icon name="check" size={12} className="text-ok" />
                ) : (
                  <span className="h-1.5 w-1.5 rounded-full bg-line-strong" />
                )}
                {s.label}
              </span>
            </Tooltip>
            {i < stages.length - 1 && <span className={`h-px min-w-3 flex-1 ${reached[i + 1] ? "bg-line-strong" : "bg-line"}`} />}
          </li>
        );
      })}
    </ol>
  );
}
