import { describe, expect, it } from "vitest";
import type { PlanTask, RunEvent } from "../api/types";
import { outline, slug } from "../components/report/ReportPanel";
import { elapsedMs, riskOf, taskViews } from "./runModel";

const task = (id: string, extra: Partial<PlanTask> = {}): PlanTask => ({
  id,
  title: `Title ${id}`,
  question: `Question ${id}`,
  kind: "research",
  status: "pending",
  depends_on: [],
  round: 1,
  evidence: null,
  error: null,
  entity: null,
  attribute: null,
  attempts: 0,
  ...extra,
});

let seq = 0;
const ev = (type: string, ts: string, data: Record<string, unknown>): RunEvent => ({ seq: ++seq, type, ts, data });

describe("taskViews", () => {
  const tasks = [task("r2-gap1", { round: 2 }), task("r1-t1", { status: "done" }), task("r1-t2"), task("r1-t3")];
  const events = [
    ev("task_started", "2026-12-06T10:00:00Z", { task_id: "r1-t1" }),
    ev("task_started", "2026-12-06T10:00:01Z", { task_id: "r1-t2" }),
    ev("task_completed", "2026-12-06T10:00:30Z", { task_id: "r1-t1", status: "done" }),
  ];

  it("numbers tasks in plan order, by round", () => {
    const views = taskViews(tasks, events, "running");
    expect(views.map((v) => v.label)).toEqual(["Task 1 · Title r1-t1", "Task 2 · Title r1-t2", "Task 3 · Title r1-t3", "Task 4 · Title r2-gap1"]);
  });

  it("shows Running only for a started, unfinished task in an active run", () => {
    const states = (phase: "running" | "failed") => Object.fromEntries(taskViews(tasks, events, phase).map((v) => [v.task.id, v.state]));
    expect(states("running")).toEqual({ "r1-t1": "completed", "r1-t2": "running", "r1-t3": "pending", "r2-gap1": "pending" });
    // once the run has ended, an unfinished task is not "running" any more
    expect(states("failed")["r1-t2"]).toBe("pending");
  });

  it("times tasks from their events, keeping the latest attempt", () => {
    const retried = [
      ...events,
      ev("task_started", "2026-12-06T10:01:00Z", { task_id: "r1-t1" }),
      ev("task_completed", "2026-12-06T10:01:05Z", { task_id: "r1-t1", status: "done" }),
    ];
    const t1 = taskViews(tasks, retried, "running").find((v) => v.task.id === "r1-t1")!;
    expect(t1.durationMs).toBe(5000);
    expect(t1.timing.starts).toBe(2);
  });
});

describe("helpers", () => {
  it("measures elapsed time to the finish, or to now while running", () => {
    expect(elapsedMs("2026-12-06T10:00:00Z", "2026-12-06T10:02:00Z", 0)).toBe(120_000);
    expect(elapsedMs("2026-12-06T10:00:00Z", null, Date.parse("2026-12-06T10:00:05Z"))).toBe(5000);
  });

  it("derives risk from the tool permission", () => {
    expect(riskOf("read")).toBe("low");
    expect(riskOf("write")).toBe("medium");
    expect(riskOf("destructive")).toBe("high");
  });

  it("outlines the report's headings, ignoring code blocks", () => {
    const md = "# Title\n\n## Executive summary\ntext\n```\n## not a heading\n```\n### Pricing *details*\n";
    expect(outline(md)).toEqual([
      { level: 2, text: "Executive summary", id: "h-executive-summary" },
      { level: 3, text: "Pricing details", id: "h-pricing-details" },
    ]);
    expect(slug("Key Findings (2026)")).toBe("h-key-findings-2026");
  });
});
