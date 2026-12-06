# Frontend redesign: Research Intelligence workspace

Status: implemented 2026-12-06 (see "What was built" at the end). This document is the brief's steps 1–7: what exists, how
backend data maps to the new screens, what the backend does not expose, and the architecture.

## 1–2. What existed

`frontend/src` (Vite, React 19, TypeScript, Tailwind 4): one page with a header (readiness, approvals inbox, token), a
session sidebar, a new-run form, and a run view (plan list, event timeline, report / findings / sources / tool-call
tabs). Kept and reused: `api/client.ts`, `api/sse.ts` (fetch-based SSE, tested), `hooks/useRun.ts` (stream + resume +
await polling), the safe Markdown renderer, `safeHref`, and the event descriptions (now richer).

## 3–4. Backend contracts used (nothing invented)

| Endpoint | Used for |
|---|---|
| `GET /ready` | header status: default profile, provider, llm / postgres / redis checks |
| `GET /api/v1/models` | model choice on the research home; provider and model in the inspector |
| `GET /api/v1/runs` | sidebar (active / completed / failed), recent research, reports library |
| `GET /api/v1/runs/{id}` | run workspace: tasks, sources, findings, coverage, usage, report, actions, limits |
| `GET /api/v1/runs/{id}/stream` (SSE), `…/events` | live activity feed, task start / finish times, running state |
| `GET /api/v1/runs/{id}/tool-calls` | inspector: tool, status, attempts, duration, error, start time |
| `POST /api/v1/runs`, `…/cancel`, `…/clarification`, `POST /sessions/{id}/runs` | start, cancel, answer, follow up |
| `GET /api/v1/approvals`, `POST …/{id}/decision` | approvals center and run approval cards |
| `GET /api/v1/mcp/servers`, `GET /api/v1/tools` | inspector: MCP connections and discovered tools |
| `GET /api/v1/audit?run_id=` | inspector: audit trail |
| `GET /api/v1/runs/{id}/report?format=md|html|pdf` | report export |

Events actually emitted (`run_executor.py`, `orchestration/nodes/*`): `run_queued`, `run_status` (phase, error,
awaiting), `task_spec`, `clarification_requested` / `_answered`, `session_recalled`, `recall_failed`, `plan_created`,
`plan_expanded`, `plan_extended`, `plan_fallback`, `discovery_empty`, `task_started`, `tool_call`, `evidence_nudge`,
`findings_extracted`, `task_completed`, `evaluation`, `replan`, `budget_exhausted`, `report_ready`,
`actions_proposed` / `_not_proposed` / `_unavailable`, `approval_requested`, `approval_resolved`, `action_executed`,
`cancel_requested`, `run_suspended`, `run_resumed`, `run_recovered`.

## 5. Mapping to the brief

| Brief | Source of truth |
|---|---|
| Elapsed time | `created_at` → `finished_at` (or now while active) |
| Current round | `round` of `limits.max_rounds` |
| Tasks done / total | `tasks[].status` |
| AI requests, tokens, cost | `usage.llm_calls`, `input_tokens`, `output_tokens`, `cost_usd` (`cost_complete=false` → "at least") |
| Tool calls | `usage.tool_calls` of `limits.max_tool_calls` |
| Task "Running" | a `task_started` event with no `task_completed` yet, while the run is active. Never inferred otherwise |
| Task start / finish / duration | timestamps of those two events |
| Task description | `question` (newly exposed, below) |
| Assigned workflow node | `kind`: discover → Discovery, research → Research, analyze → Analysis |
| Dependencies | `depends_on` |
| Source relevance | **not available.** `score` is a reliability score from the site's type (official, reference, press, community). Shown as "reliability", with that explanation |
| Source verification | derived: the number of verified findings quoting that source |
| Source ↔ task | `task_ids` (newly exposed, below) |
| Verified vs model interpretation | findings carry `verified` (quote found on the page, value in the quote); the report is model-written prose over verified findings |
| Comparison table, conflicts, gaps | `coverage` cells (`covered`, `weak`, `conflict`, `missing`); gaps also from the last `evaluation` event |
| Risk level | derived from the tool's `permission` (`read` low, `write` medium, `destructive` high), labelled as such |

Task statuses shown: Pending, Running, Completed, Failed, Blocked (a dependency failed). The brief's "Queued" and
"Skipped" have no backend state and are not shown. "Waiting for approval" applies to actions, not tasks: it is shown
on the run and on its actions.

## 6. Missing contracts

Exposed in this change (the data was already stored; additive, no behaviour change):
- `TaskOut.question`, `entity`, `attribute`, `attempts`;
- `SourceOut.task_ids`.

Not available, so not shown (proposals for a later change):
- **Per-LLM-call events** (`llm_call_started` / `llm_call_completed` with node, model, latency, tokens). Today only
  the running totals in `usage` exist. Proposal: have the gateway emit an event per call through the run's event log;
  the inspector would list them.
- **Source publication date and retrieval time.** Not captured by the research tools. Proposal: `fetched_at` on
  `Source` at fetch time; publication date would need page metadata extraction.
- **Per-source relevance score.** Proposal: store the retrieval rank or an LLM relevance judgement on `Source`.
- **Tool arguments and results per call.** The journal stores only a hash of the arguments, by design (no secrets
  in the audit trail). Not proposed.
- **"Saved reports" as an entity.** A report belongs to a completed run; the reports view lists completed runs.
- **Research mode.** The backend has no mode. The home offers depth presets that set existing limits (rounds, tool
  calls, parallel tasks) and shows exactly what they set.

## 7. Architecture

```
src/
  api/        client.ts, sse.ts, types.ts                  (transport and typed contracts)
  hooks/      useRun (stream + state), useRuns, usePoll, useNow
  lib/        format, events (event → component, kind, human text), runModel (task status, numbering, timing),
              theme, glossary (plain-language metric explanations)
  components/
    shell/      AppShell, Sidebar, TopBar, AuthBanner
    home/       ResearchHome (objective, depth, model, advanced limits, recent research, recent reports)
    run/        RunWorkspace, RunHeader, MetricsStrip, AttentionPanel (clarification, approvals)
    tasks/      TaskTimeline
    activity/   ActivityFeed
    evidence/   SourcesExplorer, FindingsAnalysis
    report/     ReportPanel
    approvals/  ApprovalsCenter, ApprovalCard
    inspector/  TechnicalInspector
    settings/   SettingsPage, ReportsLibrary
    ui/         primitives (Badge, StatusDot, Tooltip, Panel, Empty, ErrorNote, Tabs, JsonBlock)
```

Routing is in the URL hash (`#/`, `#/runs/<id>[/sources|findings|report|inspector]`, `#/approvals`, `#/reports`,
`#/settings`). The theme (dark default,
light available) is a class on `<html>`, stored in `localStorage`. Fonts are bundled (Inter, JetBrains Mono): the page's
CSP forbids remote fonts.

## What was built

- **Shell:** sidebar (brand, New research, Research home, Approvals with a pending count, Reports, Settings, history
  searchable and grouped into Active / Completed / Failed & cancelled, each run with title, relative date and status
  dot), a top bar (page title, system status from `/ready` with a per-check tooltip, theme toggle), and an inline
  sign-in banner whenever the API answers 401. Below 1024 px the sidebar becomes a drawer.
- **Research home:** a large objective editor (word count, a nudge under 8 words, Ctrl+Enter), depth presets that
  show the limits they set, model cards (local vs hosted, availability), advanced limits, example objectives, tips,
  recent research and recent reports.
- **Run workspace:**
  - header: objective, copyable run ID, status, start time, live elapsed time, model profile, stop reason, cancel
    with confirmation;
  - seven metrics with plain-language tooltips (round of max, tasks done of total, AI requests, tool uses of max,
    tokens in and out, cost with cap);
  - clarification and approval cards first, when the run waits;
  - tabs: Execution, Sources, Findings, Report, and the technical inspector behind a toggle (off by default, can be
    made default in Settings).
- **Execution tab:** a workflow stage tracker (each stage lit by the event that proves it), the task timeline by
  round (Task N · title, the planner's question, workflow node, subject and attribute, evidence, retries, "after Task
  N" dependencies, start, finish and duration; hovering highlights a task's dependencies and dependents), proposed
  actions, a follow-up box, and a sticky activity feed (component name, plain-language text, filters, expandable raw
  event).
- **Sources, Findings, Report, Approvals center, Reports library, Settings**, as mapped in §5.
- **Visual system:** CSS-variable tokens for dark (deep navy, default) and light themes; indigo-violet accent and
  electric-blue signal used sparingly; Inter and JetBrains Mono bundled; a faint measurement grid behind content;
  short entrance animations, a sweep on running runs, a soft pulse on running items, all off under
  `prefers-reduced-motion`.

## Verification (2026-12-06)

- `tsc -b` (strict) clean; `vite build` succeeds; vitest: 16 tests, including the task-state rules (a task is Running
  only between its `task_started` and `task_completed` events, and never once the run has ended), task numbering and
  timing across retries, risk mapping, and the report outline (headings inside code blocks ignored).
- Backend: 249 tests pass; `test_runs.py` now checks the newly exposed task and source fields.
- Docker: images rebuilt, stack healthy. Through nginx: the page, `theme-init.js` (no inline script, CSP intact),
  CSS and the bundled fonts load. From inside the api container (the token read from its environment, never
  printed): run detail returns `question`, `entity`, `attribute`, `attempts` and `task_ids` for existing runs; MCP
  status, the tool list and the audit trail answer.
- **Not done: looking at it in a browser.** No browser automation was available in this session; layout, contrast
  and interaction need a manual pass in both themes and at tablet width.
