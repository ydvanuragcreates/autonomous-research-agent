# API Design

Status: **Draft for approval** · Implemented subset: see [Implemented in Phase 3](#implemented-in-phase-3-extended-in-phase-4) · Base path: `/api/v1` · JSON over HTTPS · Run events over SSE

## Conventions
- **Auth**: `Authorization: Bearer <token>`. Phase 1–6 uses one dev user and a static token from the
  environment. Real auth is pending decision (see architecture §16).
- **IDs**: UUIDv7 strings. **Time**: RFC 3339 UTC.
- **Errors**: RFC 9457 problem details:
  ```json
  {"type": "https://errors.local/run-not-found", "title": "Run not found",
   "status": 404, "detail": "…", "trace_id": "…"}
  ```
- **Long operations** return `202 Accepted` with the resource. Progress arrives over SSE.
- **Pagination**: `?limit=50&cursor=<opaque>` → `{"items": [...], "next_cursor": "…" | null}`.
- **Idempotency**: `POST` endpoints that create runs or decisions accept an `Idempotency-Key` header.

## Sessions
| Method | Path | Body / Query | Response |
|---|---|---|---|
| POST | `/sessions` | `{title?}` | `201 Session` |
| GET | `/sessions` | `limit, cursor` | `Page<SessionSummary>` |
| GET | `/sessions/{session_id}` | | `Session` (with runs summary) |
| DELETE | `/sessions/{session_id}` | | `204` (soft delete) |
| GET | `/sessions/{session_id}/messages` | `limit, cursor` | `Page<Message>` |
| GET | `/sessions/{session_id}/sources` | `limit, cursor, type?` | `Page<Source>` |
| GET | `/sessions/{session_id}/findings` | `subject?, attribute?, status?` | `Page<Finding>` |

## Runs
| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/sessions/{session_id}/runs` | `CreateRun` | `202 Run` |
| GET | `/runs/{run_id}` | | `RunDetail` |
| GET | `/runs/{run_id}/events` | header `Last-Event-ID?` | `text/event-stream` |
| POST | `/runs/{run_id}/clarification` | `{answer: string}` | `202 Run` |
| POST | `/runs/{run_id}/plan-decision` | `{decision: "approve"\|"reject", edits?: PlanEdit[]}` | `202 Run` |
| POST | `/runs/{run_id}/cancel` | `{reason?}` | `202 Run` |
| GET | `/runs/{run_id}/tool-invocations` | `limit, cursor` | `Page<ToolInvocation>` |
| GET | `/runs/{run_id}/report` | `?format=md\|html\|pdf` | file download (`Content-Disposition`) |
| GET | `/runs/{run_id}/report.json` | | `Report` (structured, with citations and coverage) |

A follow-up question is just another run: `POST /sessions/{id}/runs` with `mode: "follow_up"`. It reuses
the session's findings and researches only what is missing.

```jsonc
// CreateRun
{
  "objective": "Research the top five AI recruitment platforms…",
  "mode": "research",                 // research | follow_up
  "parent_run_id": null,
  "options": {
    "require_plan_approval": false,
    "model_profile": "default",       // name from config, never a raw API key or URL
    "budget": {"max_iterations": 3, "max_tool_calls": 80, "max_cost_usd": 2.0, "max_wall_time_s": 1200}
  }
}

// RunDetail
{
  "id": "…", "session_id": "…", "objective": "…", "mode": "research",
  "status": "running",                // pending|running|awaiting_input|completed|failed|cancelled
  "awaiting": null,                   // {"kind": "approval"|"clarification"|"plan", "ref_id": "…"}
  "stage": "research", "iteration": 1,
  "task_spec": { "goal": "…", "entities": […], "attributes": […], "constraints": {…} },
  "tasks": [{"id": "…", "kind": "research", "title": "…", "status": "done", "depends_on": []}],
  "usage": {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "tool_calls": 0},
  "model": {"provider": "ollama", "model": "qwen2.5:3b"},
  "trace_id": "…", "created_at": "…", "finished_at": null, "error": null
}
```

## Approvals
| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/approvals` | `?status=pending&run_id=` | `Page<Approval>` |
| GET | `/approvals/{approval_id}` | | `Approval` |
| POST | `/approvals/{approval_id}/decision` | `{decision: "approve"\|"reject", reason?}` | `200 Approval` |

```jsonc
// Approval
{
  "id": "…", "run_id": "…", "status": "pending",
  "tool": {"server": "filesystem", "name": "write_file", "permission": "write"},
  "summary": "Write report to workspace/reports/ai-recruitment.md",
  "arguments": {"path": "reports/ai-recruitment.md", "content": "…(truncated)"},
  "risk": "medium", "reason_required": "write tool after reading external content",
  "created_at": "…"
}
```
Deciding an approval that is not `pending` returns `409`. Approving runs the tool **exactly** with the
arguments shown. Edited arguments are not accepted in v1, to keep what was approved and what ran identical.

## Tools and models (read-only, admin refresh)
| Method | Path | Response |
|---|---|---|
| GET | `/tools` | `[{qualified_name, server, description, permission, enabled, input_schema}]` |
| POST | `/tools/refresh` (admin) | `202` and re-discovery of all servers |
| GET | `/mcp/servers` | `[{name, transport, status, tool_count, last_refreshed_at, error?}]` |
| GET | `/models` | `[{profile, roles: {role: {provider, model}}, capabilities}]` |

## Health
`GET /health` (liveness) · `GET /ready` (DB, Redis, at least one LLM provider, MCP manager status).

## Event stream (SSE)

`GET /runs/{run_id}/events`. It replays from Redis Stream entries after `Last-Event-ID`, then follows live.
The server sends a `: keepalive` comment every 15 s and closes after `run.finished` has been delivered.

Envelope (the SSE `id` is the stream entry id; `event` is the type):
```jsonc
{"run_id": "…", "seq": 42, "type": "tool.completed", "ts": "…", "trace_id": "…", "data": {…}}
```

| Type | `data` |
|---|---|
| `run.status` | `{status, stage, awaiting?}` |
| `node.started` / `node.completed` | `{node, task_id?, duration_ms?}` |
| `plan.updated` | `{tasks: TaskSummary[], reason}` |
| `task.updated` | `{task_id, status, attempts}` |
| `tool.started` | `{invocation_id, server, tool, arguments_preview, task_id}` |
| `tool.completed` | `{invocation_id, duration_ms, cached, result_preview}` |
| `tool.failed` | `{invocation_id, error_type, message, will_retry}` |
| `approval.requested` / `approval.resolved` | `{approval_id, summary, decision?}` |
| `clarification.requested` | `{questions: string[]}` |
| `source.added` | `{source_id, url, title, source_type}` |
| `finding.added` | `{finding_id, subject, attribute, verified}` |
| `evaluation.completed` | `{iteration, coverage_pct, gaps: n, conflicts: n, decision}` |
| `usage.updated` | `{tokens_in, tokens_out, cost_usd, tool_calls}` |
| `report.ready` | `{report_id, is_partial}` |
| `run.finished` | `{status, error?}` |

Events contain **progress and results, not model reasoning**. Prompts and chain-of-thought are never streamed.
Previews are truncated (≤ 500 chars) and redacted.


## Implemented in Phase 3 (extended in Phases 4 and 5)
A subset of the design. Phase 5 additions are listed in the next section.

| Method | Path | Body / Query | Response |
|---|---|---|---|
| POST | `/runs` | `{objective, profile?, options?}` | `202 RunSummary` |
| GET | `/runs` | | `RunSummary[]` (newest first) |
| GET | `/runs/{run_id}` | | `RunDetail`: phase, limits, task_spec, tasks (with evidence level), sources (with type and score), findings (each with its verification result), coverage matrix, usage, stop_reason, report (with metrics) |
| GET | `/runs/{run_id}/events` | `after=<seq>` | `RunEvent[]` (`seq, type, ts, data`). Polling replaces SSE until Phase 5 |
| POST | `/runs/{run_id}/clarification` | `{answer}` | `202 RunSummary`; `409` if the run is not awaiting input |
| POST | `/runs/{run_id}/cancel` | | `RunSummary` |
| GET | `/runs/{run_id}/report` | | `text/markdown` attachment; `404` until ready |

`options`: `max_rounds` (1–5), `max_tool_calls` (1–200), `max_parallel_tasks` (1–8), `max_cost_usd`,
`max_wall_time_s`, `allow_clarification`. Out-of-range values give `422`, and so does an unknown
`profile`. Phases are `queued`, `running`, `awaiting_input`, `completed`, `failed`, and `cancelled`.
Errors use FastAPI's `{"detail": ...}` shape for now; RFC 9457 problem details come with Phase 5.

Phase 4 adds these to `RunDetail`:
- `findings[]`: `subject, attribute, value, claim, quote, url, quote_score, quote_verified,
  value_grounded, subject_grounded, verified, reason, source_type, source_score`.
- `coverage`: `{subjects, attributes, cells[]}`. Each cell has a `status` (`covered`, `weak`,
  `conflict` or `missing`) and the values shown.
- `report.metrics`: `findings, verified_findings, verification_rate, cited_findings, citations,
  uncited_paragraphs, coverage_ratio, conflicts`.

There is a new event, `findings_extracted`, with `{task_id, pages, findings, verified, failed_chunks}`.

## Implemented in Phase 5
Runs and sessions are durable when `DATABASE_URL`/`REDIS_URL` are set (in memory otherwise).

| Method | Path | Body / Query | Response |
|---|---|---|---|
| POST | `/runs` | adds `session_id?` (a new session is created when omitted) | `202 RunSummary` (now with `session_id`, `parent_run_id`) |
| GET | `/runs/{run_id}/stream` | `after=<seq>` or header `Last-Event-ID` | `text/event-stream` (see below) |
| GET | `/runs/{run_id}/tool-calls` | | `ToolCall[]`: `id, tool, status, args_hash, attempts, duration_ms, error, started_at`. Status `cached` marks a call answered from the run's cache, e.g. after a resume |
| POST | `/sessions` | `{title}` | `201 Session` (`id, title, created_at`) |
| GET | `/sessions` | | `Session[]` (newest first) |
| GET | `/sessions/{id}` | | `Session` + `runs: RunSummary[]` |
| GET | `/sessions/{id}/findings` | `verified_only=true` | `Finding[]` from all runs of the session, de-duplicated |
| POST | `/sessions/{id}/runs` | `{objective, profile?, options?, parent_run_id?}` | `202 RunSummary`; `404` for an unknown session or parent; `409` if the parent is in another session |

**Follow-up runs.** A run in a session first recalls the verified findings (and their sources) of the
session's earlier *completed* runs (event `session_recalled`). If the request has an entity x attribute
matrix, planning skips the LLM planner and creates one task per cell that is still missing,
conflicting or weak (`plan_created` with `follow_up: true`); with everything covered, the run goes
straight to the report.

**SSE as implemented.** Each event is `id: <seq>`, `event: <type>`, `data: {"seq", "ts", "data"}`.
The event types are the ones `/events` returns, not yet the dotted names designed above. A
`: keep-alive` comment is sent every 15 s while idle. The stream ends with `event: end` (`{"phase"}`)
once the run is terminal or waiting for input; reconnecting with `Last-Event-ID` replays only what
came after it.

**Restart behaviour.** On startup, runs that a previous process left `queued` or `running` are
resumed from their last checkpoint (`run_recovered` event); a graceful shutdown leaves running runs
`running` (`run_suspended`) so the next process continues them. Completed tasks are not repeated; the
in-flight task re-runs, and its read-tool calls are served from the Redis cache.

New events: `session_recalled {findings, sources, runs}`, `recall_failed`, `run_recovered`,
`run_suspended`, `run_resumed`.


## Implemented in Phase 6

| Method | Path | Body / Query | Response |
|---|---|---|---|
| GET | `/approvals` | `status?` (`pending`, `approved`, `rejected`, `expired`), `run_id?` | `Approval[]` (oldest first; not paginated yet) |
| GET | `/approvals/{id}` | | `Approval` |
| POST | `/approvals/{id}/decision` | `{decision: "approve"\|"reject", reason?}` | `200 Approval`; `404` unknown; `409` already decided, or the run is no longer waiting for it |
| GET | `/audit` | `run_id?`, `limit` (≤ 1000) | `AuditEntry[]` newest first: `id, ts, actor, event, run_id, details` |
| GET | `/metrics/runs` | `limit` (≤ 500) | `{summary, runs[]}`: per run tokens, cost (`cost_complete` false when a model has no price), duration, tool success and duplicate rates, refused calls, verification rate, coverage |
| GET | `/ready` | | `200 {status, checks: {llm, postgres?, redis?}}`, or `503` with the same body |

`Approval` as implemented: `id, run_id, action_id, tool, permission, arguments` (as shown to the
reviewer; values under secret-looking keys masked, `{{report}}` explained), `summary, reason, status,
decided_by, decision_reason, created_at, decided_at`. `RunDetail` gains `actions[]` (the proposed calls
with their final status: `succeeded`, `failed`, `rejected`, `outcome_unknown`, ...).

**Flow.** A run whose objective asks for an action pauses after its report with phase
`awaiting_input` and `awaiting = {type: "approval", approvals: [...]}`; events `approval_requested`.
Each decision emits `approval_resolved`; deciding the last pending one resumes the run, which runs the
approved calls (`action_executed`) and appends an "Actions" section to the report. Cancelling the run
expires its pending approvals. The clarification endpoint refuses runs that wait for approval.

Audit events: `run.created`, `run.cancelled`, `run.recovered`, `clarification.answered`,
`approval.requested`, `approval.decided`, `approval.expired`, `action.executed`, `auth.failed`
(method and path only).


## Implemented in Phase 7

| Method | Path | Body / Query | Response |
|---|---|---|---|
| GET | `/runs/{run_id}/report` | `format=md\|html\|pdf` (default `md`) | attachment (`research-<id>.<ext>`); `404` until ready; `422` other formats |

HTML is a standalone document with a Content-Security-Policy (no scripts, remote styles or images);
raw HTML in the report is escaped, images are never rendered, links are http(s) only. PDF uses a
Unicode font when one is available (DejaVu in the Docker image).

**Process split.** With `RUN_ROLE=api` the endpoints are unchanged, but runs execute in the worker:
`POST /runs`, `POST .../clarification`, the last `POST /approvals/{id}/decision` and
`POST .../cancel` record the request in the run and return at once. A cancel therefore returns the run
still in its current phase; it becomes `cancelled` when the worker acts (event `cancel_requested`
first). `awaiting` now also carries `interrupt_id`.

**Event names as implemented** (the dotted names above were a draft): `run_queued`, `run_status
{phase, awaiting?, error?}`, `task_spec {spec}`, `clarification_requested {questions}`,
`clarification_answered`, `session_recalled`, `recall_failed`, `plan_created {tasks, follow_up?}`,
`plan_expanded`, `plan_extended`, `plan_fallback`, `discovery_empty`, `task_started {task_id, title,
kind}`, `tool_call {task_id, tool, status, duration_ms}`, `evidence_nudge`, `task_completed {task_id,
status, evidence, sources, findings, verified, error}`, `evaluation {round, sufficient, gaps, issues,
coverage, verification_rate}`, `budget_exhausted {reason}`, `report_ready`, `actions_proposed`,
`actions_not_proposed`, `actions_unavailable`, `approval_requested`, `approval_resolved`,
`action_executed`, `cancel_requested`, `run_recovered`, `run_suspended`, `run_resumed`. The stream
ends with `event: end {phase}` when the run finishes or waits for input.
