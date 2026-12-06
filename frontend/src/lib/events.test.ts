import { describe as suite, expect, it } from "vitest";
import { describe } from "./events";
import { duration, safeHref, toolName } from "./format";

const event = (type: string, data: Record<string, unknown> = {}) => ({ seq: 1, ts: "2026-12-06T10:00:00Z", type, data });

suite("describe", () => {
  it("summarises task completion with counts, the component and the task's label", () => {
    const e = describe(event("task_completed", { task_id: "r1-t1", status: "done", findings: 3, verified: 2, sources: 2 }), {
      taskLabel: (id) => (id === "r1-t1" ? "Task 1 · Research Acme pricing" : undefined),
    });
    expect(e.title).toBe("Completed Task 1 · Research Acme pricing");
    expect(e.actor).toBe("Research agent");
    expect(e.tone).toBe("good");
    expect(e.detail).toBe("3 findings (2 verified) from 2 sources");
    expect(e.taskId).toBe("r1-t1");
    expect(e.category).toBe("milestone");
  });

  it("falls back to the raw task id without a plan", () => {
    expect(describe(event("task_started", { task_id: "r2-gap1" })).title).toBe("Started r2-gap1");
  });

  it("marks failures, approvals and tool uses", () => {
    expect(describe(event("run_status", { phase: "failed", error: "boom" }))).toMatchObject({ tone: "bad", detail: "boom" });
    const approval = describe(event("approval_requested", { tool: "workspace__save_file", summary: "save" }));
    expect(approval).toMatchObject({ tone: "warn", category: "attention", title: "Waiting for approval: save file" });
    const tool = describe(event("tool_call", { tool: "research__web_search", status: "cached", duration_ms: 3 }));
    expect(tool).toMatchObject({ category: "tool", title: "Used web search", actor: "MCP tool client" });
    expect(tool.detail).toContain("reused an earlier result");
    expect(describe(event("task_spec", { spec: { entities: ["Acme", "Globex"], attributes: ["price"] } })).detail).toBe(
      "Subjects: Acme, Globex · Looking for: price",
    );
  });

  it("reports evaluation gaps in plain words", () => {
    const e = describe(event("evaluation", { sufficient: false, gaps: ["Globex price"], coverage: 0.5 }));
    expect(e.title).toBe("Identified 1 gap in the research");
    expect(e.detail).toBe("Globex price · coverage 50%");
  });

  it("keeps the raw data for the technical view, and shows unknown events by name", () => {
    const e = describe(event("something_new", { x: 1 }));
    expect(e.title).toBe("something new");
    expect(e.data).toEqual({ x: 1 });
  });
});

suite("format", () => {
  it("allows only http(s) links", () => {
    expect(safeHref("https://acme.test/p")).toBe("https://acme.test/p");
    expect(safeHref("javascript:alert(1)")).toBeUndefined();
    expect(safeHref("data:text/html,x")).toBeUndefined();
    expect(safeHref("not a url")).toBeUndefined();
  });

  it("formats durations and tool names", () => {
    expect(duration(950)).toBe("950 ms");
    expect(duration(84_000)).toBe("1m 24s");
    expect(duration(3_960_000)).toBe("1h 06m");
    expect(toolName("research__fetch_page")).toBe("fetch page");
    expect(toolName("calculator")).toBe("calculator");
  });
});
