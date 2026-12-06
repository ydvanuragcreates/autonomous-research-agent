// Human-readable activity for run events, as emitted by backend/app/orchestration/nodes/* and
// backend/app/execution/run_executor.py. Each entry names the component that acted, says what happened in plain
// words, and keeps the raw event for the "technical details" view. Unknown events still show, by name.
import type { RunEvent } from "../api/types";
import { duration, plural, toolName } from "./format";

export type Tone = "info" | "good" | "warn" | "bad" | "muted";
export type Category = "milestone" | "tool" | "attention" | "system";

export interface ActivityEntry {
  seq: number;
  ts: string;
  type: string;
  actor: string;
  category: Category;
  title: string;
  detail?: string;
  tone: Tone;
  taskId?: string;
  data: Record<string, unknown>;
}

/** Backward-compatible name: entries are used by tests and the feed alike. */
export type TimelineEntry = ActivityEntry;

export interface DescribeContext {
  /** "Task 2 · Research Globex pricing" for a task id, when the plan is known. */
  taskLabel?: (id: string) => string | undefined;
}

const str = (v: unknown): string => (v === null || v === undefined ? "" : String(v));
const list = (v: unknown): string[] => (Array.isArray(v) ? v.map(str) : []);
const num = (v: unknown): number => (typeof v === "number" ? v : Number(v) || 0);

const ACTOR: Record<string, string> = {
  run_queued: "Run controller",
  run_status: "Run controller",
  run_suspended: "Run controller",
  run_resumed: "Run controller",
  run_recovered: "Run controller",
  cancel_requested: "Run controller",
  task_spec: "Objective analyst",
  clarification_requested: "Objective analyst",
  clarification_answered: "Objective analyst",
  session_recalled: "Session memory",
  recall_failed: "Session memory",
  plan_created: "Planning agent",
  plan_expanded: "Planning agent",
  plan_extended: "Planning agent",
  plan_fallback: "Planning agent",
  discovery_empty: "Planning agent",
  replan: "Planning agent",
  budget_exhausted: "Budget guard",
  task_started: "Research agent",
  task_completed: "Research agent",
  evidence_nudge: "Research agent",
  tool_call: "MCP tool client",
  findings_extracted: "Fact extractor",
  evaluation: "Evaluation agent",
  report_ready: "Report writer",
  actions_proposed: "Action planner",
  actions_not_proposed: "Action planner",
  actions_unavailable: "Action planner",
  approval_requested: "Approval gate",
  approval_resolved: "Approval gate",
  action_executed: "Action executor",
};

const ATTENTION = new Set(["clarification_requested", "approval_requested", "budget_exhausted", "cancel_requested"]);
const SYSTEM = new Set(["run_queued", "run_suspended", "run_recovered", "run_resumed", "evidence_nudge"]);

export function describe(event: RunEvent, ctx: DescribeContext = {}): ActivityEntry {
  const d = event.data;
  const taskId = d.task_id ? str(d.task_id) : undefined;
  const task = taskId ? (ctx.taskLabel?.(taskId) ?? taskId) : "";
  const category: Category =
    event.type === "tool_call"
      ? "tool"
      : ATTENTION.has(event.type)
        ? "attention"
        : SYSTEM.has(event.type)
          ? "system"
          : "milestone";
  const entry = (title: string, tone: Tone = "info", detail?: string): ActivityEntry => ({
    seq: event.seq,
    ts: event.ts,
    type: event.type,
    actor: ACTOR[event.type] ?? "System",
    category,
    title,
    tone,
    detail: detail || undefined,
    taskId,
    data: d,
  });

  switch (event.type) {
    case "run_queued":
      return entry("Research queued", "muted", "Waiting for the worker to pick it up.");
    case "run_status": {
      const phase = str(d.phase);
      if (phase === "running") return entry("Execution started", "info");
      if (phase === "completed") return entry("Research completed", "good");
      if (phase === "failed") return entry("Research failed", "bad", str(d.error));
      if (phase === "cancelled") return entry("Research cancelled", "warn");
      if (phase === "awaiting_input") return entry("Paused for your input", "warn");
      return entry(`Status: ${phase.replace(/_/g, " ")}`, "muted");
    }
    case "task_spec": {
      const spec = (d.spec as Record<string, unknown> | undefined) ?? {};
      const entities = list(spec.entities);
      const attributes = list(spec.attributes);
      const parts = [
        entities.length ? `Subjects: ${entities.join(", ")}` : "",
        attributes.length ? `Looking for: ${attributes.join(", ")}` : "",
      ].filter(Boolean);
      return entry("Objective analysed", "info", parts.join(" · ") || undefined);
    }
    case "clarification_requested":
      return entry("Asked you a clarifying question", "warn", list(d.questions).join(" "));
    case "clarification_answered":
      return entry("Clarification received", "info");
    case "session_recalled":
      return entry(
        "Recalled earlier findings from this session",
        "info",
        `${plural(num(d.findings), "finding")} from ${plural(num(d.sources), "source")}`,
      );
    case "recall_failed":
      return entry("Could not recall earlier findings", "warn", str(d.reason));
    case "plan_created": {
      const n = list(d.tasks).length;
      return entry(d.follow_up ? `Created a follow-up plan with ${plural(n, "task")}` : `Created a research plan with ${plural(n, "task")}`, "info");
    }
    case "plan_expanded": {
      const entities = list(d.entities);
      return entry(
        `Expanded the plan with ${plural(list(d.tasks).length, "task")}`,
        "info",
        entities.length ? `Discovered: ${entities.join(", ")}` : undefined,
      );
    }
    case "plan_extended":
      return entry(`Planned round ${str(d.round)} to fill gaps`, "info", `${plural(list(d.tasks).length, "new task")}`);
    case "plan_fallback":
      return entry("Used a fallback plan", "warn", str(d.reason));
    case "discovery_empty":
      return entry("Discovery found no subjects", "warn", str(d.reason));
    case "replan":
      return entry("Additional research requested", "info");
    case "task_started":
      return entry(`Started ${task || str(d.title)}`, "muted");
    case "task_completed": {
      const ok = d.status === "done";
      const detail = ok
        ? `${plural(num(d.findings), "finding")} (${num(d.verified)} verified) from ${plural(num(d.sources), "source")}`
        : str(d.error);
      return entry(`${ok ? "Completed" : "Failed"} ${task}`, ok ? "good" : "bad", detail);
    }
    case "tool_call": {
      const status = str(d.status);
      const ok = status === "succeeded" || status === "cached";
      const how = status === "cached" ? "reused an earlier result" : status.replace(/_/g, " ");
      const ms = d.duration_ms !== undefined ? ` · ${duration(num(d.duration_ms))}` : "";
      return entry(
        `${d.auto ? "Read a page with" : "Used"} ${toolName(str(d.tool))}`,
        ok ? "muted" : "warn",
        `${how}${ms}${task ? ` · ${task}` : ""}`,
      );
    }
    case "evidence_nudge":
      return entry("Reminded to read full pages, not just search snippets", "muted", task || undefined);
    case "findings_extracted":
      return entry(
        `Extracted ${plural(num(d.findings), "fact")} from ${plural(num(d.pages), "page")}`,
        "info",
        `${num(d.verified)} verified${num(d.failed_chunks) ? ` · ${num(d.failed_chunks)} page sections failed` : ""}${task ? ` · ${task}` : ""}`,
      );
    case "evaluation": {
      const gaps = list(d.gaps);
      const coverage = d.coverage !== undefined && d.coverage !== null ? `coverage ${Math.round(num(d.coverage) * 100)}%` : "";
      if (d.sufficient) return entry("Judged the research sufficient", "good", coverage || undefined);
      return entry(
        `Identified ${plural(gaps.length, "gap")} in the research`,
        "warn",
        [gaps.join("; "), coverage].filter(Boolean).join(" · ") || undefined,
      );
    }
    case "budget_exhausted":
      return entry("Stopped: a budget limit was reached", "warn", str(d.reason));
    case "report_ready": {
      const m = (d.metrics as Record<string, unknown> | undefined) ?? {};
      return entry(
        d.is_partial ? "Wrote a partial report" : "Wrote the final report",
        d.is_partial ? "warn" : "good",
        m.citations !== undefined ? `${plural(num(m.citations), "citation")}` : undefined,
      );
    }
    case "actions_proposed": {
      const actions = Array.isArray(d.actions) ? (d.actions as Record<string, unknown>[]) : [];
      return entry(`Proposed ${plural(actions.length, "action")}`, "warn", actions.map((a) => toolName(str(a.tool))).join(", "));
    }
    case "actions_not_proposed":
    case "actions_unavailable":
      return entry("Could not propose the requested action", "warn", list(d.requested).join("; "));
    case "approval_requested":
      return entry(`Waiting for approval: ${toolName(str(d.tool))}`, "warn", str(d.summary));
    case "approval_resolved":
      return entry(
        `Approval ${str(d.decision)}: ${toolName(str(d.tool))}`,
        d.decision === "approved" ? "good" : "warn",
      );
    case "action_executed":
      return entry(
        `Action ${str(d.status).replace(/_/g, " ")}: ${toolName(str(d.tool))}`,
        d.status === "succeeded" ? "good" : "bad",
      );
    case "cancel_requested":
      return entry("Cancellation requested", "warn");
    case "run_suspended":
      return entry("Execution suspended", "warn", str(d.reason));
    case "run_recovered":
      return entry("Execution recovered after a restart", "info");
    case "run_resumed":
      return entry("Execution resumed", "info");
    default:
      return entry(event.type.replace(/_/g, " "), "muted");
  }
}

/** Events that change what GET /runs/{id} returns, so the detail view should refresh. */
export const REFRESH_ON: ReadonlySet<string> = new Set([
  "run_status",
  "task_spec",
  "plan_created",
  "plan_expanded",
  "plan_extended",
  "task_started",
  "task_completed",
  "findings_extracted",
  "evaluation",
  "report_ready",
  "actions_proposed",
  "action_executed",
  "approval_requested",
  "approval_resolved",
  "session_recalled",
]);
