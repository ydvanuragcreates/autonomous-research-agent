# Architecture — Autonomous Research & Execution Agent

Status: **Draft for approval** · Last updated: 2026-12-05

Companion documents:
- [api-design.md](api-design.md): REST and SSE contracts
- [mcp-integration.md](mcp-integration.md): MCP client, tool registry, permissions
- [decisions/](decisions/): architecture decision records (ADRs)

---

## 1. Problem analysis

The system receives an open-ended objective ("research the top five AI recruitment platforms…") and must
produce a **source-backed deliverable** without inventing facts. Three properties set it apart from a chatbot:

1. **Evidence before prose.** Facts come from tool results, not from the model's memory. A report is put
   together from stored, verifiable findings.
2. **Bounded autonomy.** The agent plans and acts on its own, but only inside explicit budgets and
   permissions. Side-effecting actions pass a human gate.
3. **Long-running and recoverable.** A run takes minutes, makes dozens of tool calls, survives restarts,
   and never repeats completed work.

The hard part is reliability, not the number of features. A 3B local model will pick the wrong tool, emit
broken JSON and hallucinate citations. So the design moves every decision that *can* be deterministic out of
the LLM: permissions, deduplication, coverage tracking, comparison tables and citation checks. The model is
left with the things only a model can do: interpreting the request, planning, reading pages and writing.

## 2. Requirements

### Functional
| ID | Requirement |
|----|-------------|
| F1 | Accept an objective and turn it into a structured task spec (goal, entities, attributes, constraints, deliverable). Ask for clarification only when the request is ambiguous in a way that blocks progress. |
| F2 | Build a dependency-aware plan, run independent tasks in parallel, and re-plan when discovery reveals new entities. |
| F3 | Discover tools dynamically from MCP servers and expose only relevant, permitted tools to the model. |
| F4 | Run multi-source web research: search, fetch, extract claims with verbatim quotes, and keep attribution. |
| F5 | Detect gaps and contradictions, then run targeted follow-up research within an iteration limit. |
| F6 | Generate a report with an executive summary, comparison tables, citations, conclusions and an explicit "unknown / conflicting" section. |
| F7 | Pause for human approval before write or sensitive tool calls; resume after the decision. |
| F8 | Persist sessions, runs, findings, sources, tool history and reports; answer follow-up questions from stored research. |
| F9 | Stream live progress to the UI: stage, node, tool calls, approvals, findings. |
| F10 | Work with Ollama locally and a hosted provider in production, switched by configuration only. |

### Non-functional
| Area | Target |
|------|--------|
| Reliability | Every run ends in a terminal state (`completed`, `failed`, `cancelled`). No unbounded loops. Resuming never repeats a completed task or a side effect. |
| Safety | Default-deny for unknown or write tools. External content is never treated as instructions. All tool calls are audited. |
| Traceability | Every factual sentence in a report maps to finding → source → verbatim quote. One trace ID follows a run across logs, LangSmith and the DB. |
| Cost control | Token, cost and tool-call budgets per run, enforced in code. |
| Portability | `docker compose up` brings up the full stack. No cloud dependency for local development. |
| Maintainability | Provider- and MCP-specific code is isolated behind interfaces. The orchestration layer never imports a vendor SDK. |
| Observability | Structured JSON logs, LangSmith traces, and per-run metrics (tokens, cost, latency, tool success rate). |

## 3. System overview

```
┌──────────────────────── Frontend (React + TS + Tailwind) ────────────────────────┐
│  Sessions · Objective input · Plan · Live timeline · Tool inspector · Approvals  │
│  Sources/Findings · Report viewer/download · Follow-up chat                      │
└───────────────▲ REST (commands/queries)                ▲ SSE (run events) ──────┘
                │                                        │
┌───────────────┴──────────── API layer (FastAPI) ───────┴─────────────────────────┐
│  routers: sessions, runs, approvals, reports, tools, models, health              │
│  RunService ── starts/resumes/cancels runs; EventBus ── Redis Streams → SSE      │
└───────────────┬──────────────────────────────────────────────────────────────────┘
                │
┌───────────────▼──────────── Orchestration (LangGraph) ───────────────────────────┐
│ understand → plan → dispatch ─┬→ research_task (subgraph, ×N parallel) ─┐        │
│      ▲  (clarify interrupt)   └→ action_task (approval interrupt) ──────┤        │
│      │                                                                  ▼        │
│      │                          replan ◄── evaluate ◄── merge ◄─────────┘        │
│      │                                       │ (complete or budget hit)          │
│      │                                       ▼                                   │
│      │                                report → finalize                          │
│  State checkpointed to Postgres after every node (AsyncPostgresSaver)            │
└───────┬───────────────┬────────────────────┬──────────────────┬──────────────────┘
        │               │                    │                  │
┌───────▼─────┐ ┌───────▼────────┐ ┌─────────▼────────┐ ┌───────▼──────────────┐
│ LLM gateway │ │ Tool layer     │ │ Research engine  │ │ Memory / repositories│
│ router,     │ │ registry,      │ │ extraction, quote│ │ Postgres (+pgvector  │
│ providers,  │ │ policy,        │ │ verification,    │ │ later), Redis cache, │
│ usage/cost  │ │ executor,      │ │ source scoring,  │ │ streams, rate limits │
│             │ │ MCP clients    │ │ coverage, report │ │                      │
└──────┬──────┘ └───────┬────────┘ └──────────────────┘ └──────────────────────┘
       │                │
  Ollama / OpenAI /     MCP servers: research-server (search+fetch, Streamable HTTP),
  Anthropic / Gemini    filesystem (stdio), GitHub (remote HTTP), database-server, browser
```

### Process model
- **api**: FastAPI app. In Phases 1–6 it also runs graph executions as supervised asyncio tasks
  (`RunExecutor`). The interface lets us move execution into a separate **worker** container in Phase 7
  without code changes in nodes: events already go through Redis Streams, and state through Postgres checkpoints.
- **postgres** (with pgvector image), **redis**, **research-server** (our MCP server), **frontend**.
- On startup the executor finds runs left in `running` (crash recovery) and resumes them from their last checkpoint.

## 4. Backend module layout

Only modules with real content get created. This is the target shape, not a scaffold to generate up front.

```
backend/app/
  main.py                 app factory, lifespan (DB pool, Redis, MCP manager, executor)
  core/                   settings (pydantic-settings), logging (structlog + redaction), errors, ids
  api/v1/                 routers + dependency wiring; no business logic
  schemas/                Pydantic API models (request/response/event envelope)
  llm/
    types.py              Message, ToolSpec, ToolCall, LLMResponse, Usage, ModelCapabilities
    base.py               LLMProvider protocol
    providers/            ollama.py, anthropic.py, openai.py, gemini.py (one SDK import per file)
    structured.py         schema-constrained generation + validate/repair loop
    router.py             role → model profile mapping
    pricing.py            cost calculation from config table
  tools/
    base.py               Tool protocol, ToolDescriptor, PermissionLevel
    registry.py           unified registry (MCP + local tools), namespacing, filtering
    policy.py             allowlists, permission resolution, approval requirement
    executor.py           validate → policy → dedupe/cache → timeout/retry → audit
    local/                in-process tools (Phase 1 only, and for tests)
  mcp/
    config.py             server config models (YAML)
    manager.py            MCPClientManager: connect, list_tools, refresh, call
    adapter.py            MCP Tool ⇄ ToolDescriptor
  orchestration/
    state.py              graph state + reducers
    graph.py              graph assembly, conditional edges
    nodes/                understand.py, plan.py, dispatch.py, research.py, action.py,
                          evaluate.py, replan.py, report.py, finalize.py
    budgets.py            budget accounting and guards
    prompts/              versioned prompt templates
  research/
    extraction.py         page → findings (structured output) + chunking
    verification.py       quote verification against stored source text
    sources.py            canonicalisation, dedupe, authority/recency scoring
    coverage.py           entity × attribute coverage matrix, gap detection
    conflicts.py          contradiction detection on (subject, attribute) pairs
    report_builder.py     deterministic tables, citation mapping, gap section
  execution/
    run_executor.py       start/resume/cancel, concurrency limits, crash recovery
    events.py             event types + publisher (Redis Streams)
  database/
    models.py             SQLAlchemy 2.0 models
    session.py            async engine/session
    repositories/         one per aggregate (runs, findings, sources, approvals, …)
    migrations/           Alembic
  evaluation/             benchmark runner + metrics (Phase 6)
backend/tests/            unit/, integration/, graph/, evals/
mcp-servers/research-server/   web_search, fetch_page (FastMCP, Streamable HTTP)
mcp-servers/database-server/   narrow, typed research-data tools (Phase 4–5)
```

The suggested `agents/` directory from the brief is folded into `orchestration/nodes/`. The "agents" are
logical nodes of one graph (as the brief recommends), and a second directory would split one concept across two places.

## 5. Component responsibilities

### 5.1 Orchestration nodes (the seven logical agents)

| Logical agent | Node(s) | LLM? | Responsibility | Output |
|---|---|---|---|---|
| Task Understanding | `understand` | yes (structured) | Parse the objective into a `TaskSpec`: goal, deliverable type, entities (known or "to be discovered"), attributes to compare, constraints (time range, region, count), and an `ambiguities` list. If blocking ambiguities exist, `interrupt()` for clarification. | `TaskSpec` |
| Planning | `plan`, `replan` | yes (structured) | Build `PlanTask[]` with `depends_on`, `priority`, `kind` (`discover`/`research`/`analyze`/`action`). Discovery comes first when the entities are unknown; after discovery, `replan` expands one research task per entity × attribute group. On evaluation gaps, adds targeted tasks. | Plan diff |
| Tool Selection | inside `research_task` (`select_tools` step) | partially | **Deterministic first**: filter the registry by the policy, the task kind and tool capability tags, then rank by description relevance down to ≤ 6 tools. The model chooses only among those. Unavailable tool → fallback list from config, or the task is marked `blocked` with a reason. | Tool subset |
| Research | `research_task` subgraph | yes | Bounded ReAct loop per task (≤ `max_steps_per_task`): propose tool calls → run them via the executor → extract findings from fetched content → decide whether the task is satisfied. | Findings, sources |
| Execution | `ToolExecutor` (service) + `action_task` node | no | **The only code path that invokes tools.** Validates arguments, applies the policy, raises approval interrupts, deduplicates, caches, enforces timeouts and retries, and writes `tool_invocations` and the audit log. | `ToolResult` |
| Evaluation | `evaluate` | mixed | Deterministic: coverage matrix, quote-verification rate, source diversity per claim, conflicts between findings. LLM judge: relevance of findings to the question, unsupported synthesis. Decides `sufficient` / `needs_more` (with gap list) / `stop_budget`. | `Evaluation` |
| Report Generation | `report` | yes (+ deterministic) | Comparison tables and the gaps section are built **in code from findings**. The LLM writes the summary, analysis and conclusions and may cite only finding IDs. A post-processor checks every citation and flags uncited factual paragraphs. | `Report` |

`dispatch` (no LLM) picks the ready tasks (dependencies met, not done) and fans out with LangGraph `Send`,
capped by `max_parallel_tasks`. `merge` is a reducer join. `finalize` writes terminal status and usage.

### 5.2 Why the executor is a service and not only a node
Tools are also called inside the research subgraph. If research nodes called MCP directly, policy and audit
would be spread out and easy to bypass. Every tool call goes through `ToolExecutor.execute(call, ctx)`, so
there is exactly one choke point for permissions, approvals, budgets, deduplication and auditing.

## 6. Orchestration design (LangGraph)

### 6.1 State (kept small; large data lives in Postgres)
```python
class RunState(TypedDict):
    run_id: str; session_id: str; user_id: str
    objective: str
    task_spec: TaskSpec | None
    tasks: Annotated[dict[str, PlanTask], merge_tasks]      # id → task (status, attempts)
    finding_ids: Annotated[list[str], add_unique]           # references, not content
    source_ids: Annotated[list[str], add_unique]
    evaluation: Evaluation | None
    iteration: int                                          # research→evaluate cycles
    budget: BudgetUsage                                     # tokens, cost, tool calls, wall time
    report_id: str | None
    status: RunStatus
    error: RunError | None
```
Page contents, tool outputs and findings are stored in Postgres and referenced by ID. Checkpoints stay small,
and no node pulls more into the LLM context than it needs.

### 6.2 Control flow and termination
- `understand → (clarify?) → plan → dispatch → research_task×N / action_task → merge → evaluate`
- `evaluate` → `replan → dispatch` if `needs_more` **and** `iteration < max_iterations` **and** budget remains;
  otherwise → `report → finalize`.
- Hard guards (in `budgets.py`, checked before every LLM call and tool call): `max_iterations` (default 3),
  `max_steps_per_task` (6), `max_tool_calls` (80), `max_tokens`, `max_cost_usd`, `max_wall_time` (20 min),
  plus the LangGraph `recursion_limit`. When a guard trips, the run produces a **partial report** labelled as
  incomplete. It does not fail silently.
- Repeated-call detection: the same `(tool, canonical_args_hash)` within a run returns the cached result and
  tells the model "already executed; result reused". The duplicate rate is a tracked metric.

### 6.3 Human-in-the-loop
- `interrupt()` is used in two places: clarification (in `understand`) and approval (in `ToolExecutor`, when
  the policy requires it). Optional: plan approval (`require_plan_approval` run option).
- An approval row is created **before** the interrupt, keyed by an idempotency key derived from
  `(run_id, task_id, tool, args_hash)`. LangGraph re-runs a node from its start on resume, so the
  pre-interrupt code looks up that row instead of creating a duplicate.
- Rejection is returned to the model as a tool result ("user rejected: <reason>"), so it can choose an
  alternative. It is not treated as an error.

### 6.4 Resumption without repeated work
- The checkpointer (`AsyncPostgresSaver`, `thread_id = run_id`) resumes from the last completed super-step.
- Task status is part of the state: `dispatch` never re-dispatches `done` tasks.
- Read-only tool calls are idempotent and cached. Write tool calls record `status=started` with an
  idempotency key **before** they execute. On recovery, a write call found in `started` without a result is
  **not** retried automatically. It is surfaced to the user as "outcome unknown", because exactly-once cannot
  be guaranteed against external systems.

## 7. Data flow — example run

1. `POST /sessions/{id}/runs {objective}` → `runs` row (`pending`) → executor starts the graph → SSE `run.status`.
2. `understand`: `TaskSpec{entities: discover("AI recruitment platforms", n=5), attributes: [features, pricing,
   tech_stack, target_customers, limitations, advantages], deliverable: comparison_report}`.
3. `plan`: T1 discover the top platforms → T2 market-gap analysis (depends on T3…). Only T1 is ready.
4. `research_task(T1)`: search → fetch 4–6 listicles/analyst pages → extract candidate platforms with quotes →
   pick 5 by how often and how authoritatively they are mentioned. Findings stored, `source.added` /
   `finding.added` events.
5. `evaluate` → `replan`: expand to T3a–T3e (one per platform; attributes grouped), run in parallel.
6. Each platform task: vendor site (primary source for features and pricing) + review sites + news. Findings
   are `(subject, attribute, value, quote, source_id)`.
7. `evaluate`: coverage matrix shows `pricing` missing for 2 vendors and conflicting `founded_year` for one →
   targeted tasks → iteration 2.
8. Iteration limit reached or coverage sufficient → `report`: deterministic table (cells cite findings; empty
   cells say "Not publicly available in sources reviewed"), LLM-written analysis citing `[F12]`,
   post-processed into numbered references → `reports` row → `report.ready`.

## 8. Database schema (PostgreSQL)

All IDs are UUIDv7 (time-ordered). Timestamps are `timestamptz`. JSONB is used for flexible structures that
are validated by Pydantic at the boundaries.

```sql
users            (id PK, email UNIQUE, display_name, role TEXT CHECK (role IN ('admin','member')),
                  created_at)
user_preferences (user_id FK, key TEXT, value JSONB, PRIMARY KEY (user_id, key))

research_sessions(id PK, user_id FK, title, status TEXT, created_at, updated_at)
messages         (id PK, session_id FK, run_id FK NULL, role TEXT, content TEXT, created_at)
                  -- conversation memory; follow-ups reference prior runs

runs             (id PK, session_id FK, parent_run_id FK NULL,           -- follow-up runs
                  objective TEXT, mode TEXT,                              -- 'research' | 'follow_up'
                  task_spec JSONB, options JSONB,                         -- budgets, plan approval…
                  status TEXT,  -- pending|running|awaiting_input|completed|failed|cancelled
                  stage TEXT, iteration INT,
                  provider TEXT, model_profile JSONB,
                  tokens_in BIGINT, tokens_out BIGINT, cost_usd NUMERIC(12,6),
                  tool_calls INT, error JSONB, trace_id TEXT,
                  created_at, started_at, finished_at)

plan_tasks       (id PK, run_id FK, kind TEXT, title, description,
                  depends_on UUID[], priority INT, status TEXT,            -- pending|running|done|blocked|failed
                  attempts INT, iteration_created INT, result_summary TEXT,
                  created_at, updated_at)

tool_invocations (id PK, run_id FK, task_id FK NULL, server TEXT, tool TEXT,
                  arguments JSONB,             -- redacted per policy
                  args_hash TEXT, idempotency_key TEXT UNIQUE,
                  permission TEXT,             -- read|write|destructive
                  status TEXT,                 -- started|succeeded|failed|rejected|cached|timeout
                  attempt INT, cached BOOL, result_preview TEXT, result_ref TEXT,
                  error JSONB, duration_ms INT, started_at, finished_at)
                  INDEX (run_id, args_hash)

approvals        (id PK, run_id FK, tool_invocation_id FK, idempotency_key UNIQUE,
                  summary TEXT, payload JSONB, risk TEXT,
                  status TEXT,                 -- pending|approved|rejected|expired
                  decided_by FK NULL, reason TEXT, created_at, decided_at)

sources          (id PK, session_id FK, url TEXT, canonical_url TEXT, title, publisher,
                  published_at NULL, retrieved_at, source_type TEXT,     -- primary|secondary|aggregator|unknown
                  authority_score REAL, content_hash TEXT, content_text TEXT,
                  UNIQUE (session_id, canonical_url))

findings         (id PK, session_id FK, run_id FK, task_id FK, source_id FK,
                  subject TEXT, attribute TEXT, value JSONB, claim TEXT,
                  quote TEXT, quote_verified BOOL,
                  confidence REAL, status TEXT,        -- supported|conflicting|unverified|superseded
                  created_at,
                  embedding vector(768) NULL)          -- added only when semantic recall is needed
                  INDEX (session_id, subject, attribute)

finding_conflicts(id PK, session_id FK, finding_a FK, finding_b FK, note TEXT,
                  resolution TEXT NULL, created_at)

reports          (id PK, run_id FK, session_id FK, version INT, title,
                  content_md TEXT, citations JSONB, coverage JSONB, is_partial BOOL, created_at)

llm_calls        (id PK, run_id FK, node TEXT, provider, model,
                  tokens_in INT, tokens_out INT, cost_usd NUMERIC(12,6),
                  latency_ms INT, status TEXT, error_type TEXT NULL, created_at)

audit_log        (id BIGSERIAL PK, ts, actor TEXT, run_id NULL, event TEXT, details JSONB)
                  -- append-only; app role has INSERT/SELECT only
```

LangGraph checkpoint tables are created and owned by `langgraph-checkpoint-postgres` (`checkpoints`,
`checkpoint_writes`, …) in a separate `langgraph` schema.

**Redis** holds only state that is safe to lose:

| Key | Purpose | TTL |
|---|---|---|
| `run:{id}:events` (Stream) | SSE fan-out and replay from `Last-Event-ID` | 24 h after terminal |
| `toolcache:{server}:{tool}:{args_hash}` | read-only tool result cache | 1–24 h per tool |
| `ratelimit:{provider}` | token bucket for LLM and search providers | rolling |
| `run:{id}:cancel` | cooperative cancellation flag | 1 h |
| `mcp:registry:version` | registry change notification across processes | none |

## 9. Model provider abstraction

```python
class LLMProvider(Protocol):
    name: str
    def capabilities(self, model: str) -> ModelCapabilities: ...
        # tools, json_schema, streaming, context_window, parallel_tool_calls
    async def complete(self, req: LLMRequest) -> LLMResponse: ...
    def stream(self, req: LLMRequest) -> AsyncIterator[LLMStreamEvent]: ...

LLMRequest  = (model, messages: list[Message], tools: list[ToolSpec] | None,
               tool_choice, response_schema: type[BaseModel] | None,
               temperature, max_tokens, timeout, metadata: {run_id, node})
LLMResponse = (text, tool_calls: list[ToolCall(id, name, arguments: dict)],
               stop_reason: Literal['end','tool_use','max_tokens','refusal'],
               usage: Usage(in, out, cached), raw_model: str, latency_ms)
```

- **Adapters** translate to and from each vendor format: OpenAI `tool_calls` with string-encoded arguments,
  Anthropic `tool_use` content blocks, Gemini `functionCall` parts, Ollama `message.tool_calls` with dict
  arguments. Vendor exceptions are mapped to `RateLimitError`, `ContextLengthError`, `AuthError`,
  `ProviderUnavailable`, `InvalidResponse`. Retries (exponential backoff with jitter, `Retry-After` respected)
  live in one wrapper, not in each adapter.
- **Structured output strategy** (`llm/structured.py`), chosen from capabilities and not hardcoded per node:
  1. native schema-constrained decoding (Ollama `format=<json schema>`, OpenAI `response_format`, Gemini
     `response_schema`, Anthropic structured output or forced tool);
  2. Pydantic validation;
  3. on failure, one repair attempt that sends back the validation errors;
  4. then a typed `StructuredOutputError` that the node handles (retry the task or mark it `failed`).
- **Local model specifics** (Qwen2.5 3B): `num_ctx` set explicitly (Ollama's default context is far smaller
  than the model's 32K), low temperature for planning and extraction, and at most 6 tools exposed per call.
  If native tool calling proves unreliable on 3B in the benchmarks, the capability flag
  `tools_reliable=false` switches the research loop to "tool call as structured output" (the model returns
  `{tool, arguments}` against a schema). Same loop, different encoding, and no orchestration change.
- **Router** (`llm/router.py`): roles `classify`, `plan`, `extract`, `evaluate`, `write`, each mapped to a
  `ModelProfile(provider, model, params)` in config. Phase 1 maps every role to one model.
- **Usage and cost**: every call writes `llm_calls` and adds to the run budget. Prices come from
  `config/pricing.yaml` (per model, per 1M input/output tokens); Ollama is priced at 0.
- **Why not LangChain chat models**: see ADR-0003. LangGraph does not require them, and owning the thin
  adapter gives exact control over usage accounting, error mapping and structured-output fallbacks.
  LangChain utilities (text splitters, loaders) are still used where they help.

## 10. Research intelligence engine

- **Source handling**: canonicalise URLs (strip tracking params, normalise host, follow redirects), dedupe by
  `(session_id, canonical_url)` and `content_hash`. A known URL is never fetched twice in a session.
- **Extraction**: clean the page text (trafilatura in the research server), chunk it to the model budget,
  and send each chunk with the task question to a structured `extract` call →
  `[{subject, attribute, value, claim, quote}]`.
- **Quote verification** (deterministic): normalised-whitespace, case-folded fuzzy match of `quote` against
  the stored `content_text` (threshold ≥ 0.9). Unverified → `status=unverified`. Unverified findings can be
  cited in the report only under "unverified claims", never as fact. This is the main defence against
  hallucinated evidence.
- **Source scoring** (configurable heuristics, then calibrated): `source_type` (vendor's own site = primary
  for its own features and pricing; regulators and filings = primary; analyst and press = secondary; review
  aggregators; blogs and SEO listicles get a low weight), recency against `TaskSpec.time_scope`, and domain
  allow/deny lists.
- **Cross-document analysis**: findings are grouped by `(subject, attribute)`. Agreement = several
  independent domains with compatible values. Conflict = incompatible values (normalised numbers, dates and
  enums compared in code; free text compared by an LLM judge) → `finding_conflicts`. Themes and market gaps
  are an `analyze` task over verified findings, and their output cites findings like any other claim.
- **Coverage matrix**: `entities × attributes` from the `TaskSpec`. Each cell is `covered` (≥ 1 verified
  finding from a source above threshold), `weak` (single low-authority source), `conflict`, or `missing`.
  Drives `evaluate` and the report's gaps section.
- **Research memory**: findings and sources are session-scoped and survive across runs. A follow-up run
  starts with retrieval over existing findings (SQL by subject/attribute first; pgvector only if keyword
  recall proves insufficient) and researches only the gaps.

## 11. Security model

| Threat | Control |
|---|---|
| Prompt injection via pages or tool output | Tool output is wrapped in `<untrusted_tool_output>` delimiters with a system rule that it is data. **Permissions never depend on model output**: the policy decides from the tool descriptor and config. Once a run has read external content, *any* non-read tool call requires approval regardless of config (taint rule). |
| Unauthorized or excessive tool use | Per-server and per-tool allowlist (default-deny). Permission levels `read` / `write` / `destructive`. Per-user role checks. Per-run tool budgets. |
| Malicious or compromised MCP server | MCP tool annotations (`readOnlyHint`, etc.) are treated as untrusted hints that can only *raise* the restriction, never lower it. Unknown tools default to `write` (approval required). Tool descriptions are length-limited and shown to the model as data. stdio servers start only from the config file, never from user input. A new tool appearing on refresh is disabled until allowlisted. |
| Invalid arguments | JSON Schema validation against the tool's `inputSchema` before every call. Validation errors go back to the model (counted against the step budget). |
| SSRF via `fetch_page` | The research server resolves DNS and blocks private, loopback and link-local ranges and cloud metadata IPs, allows only http/https, caps redirects and response size, and enforces timeouts. |
| Data exposure | Secrets via env or Docker secrets (`SecretStr`). A log redaction processor masks keys, tokens and emails. Tool arguments are redacted per the tool's policy before persistence. LangSmith metadata excludes user PII. |
| Filesystem abuse | The filesystem MCP server is rooted to a dedicated `workspace/` volume. Writes need approval. |
| Runaway cost / loops | Budgets in §6.2, cooperative cancellation, provider rate limiting. |

## 12. Observability

- `trace_id = run_id`, bound into a structlog context var and attached to LangSmith runs
  (`metadata={run_id, session_id, node}`), DB rows and SSE events.
- LangSmith: enabled with `LANGSMITH_TRACING=true`. Graph nodes are traced automatically; provider and tool
  calls use `@traceable` with redacted inputs.
- Metrics from the DB (Phase 6 dashboard endpoint): per-run tokens, cost, duration, tool success rate,
  duplicate rate, quote-verification rate, coverage %. OpenTelemetry export is a later option, not built now.

## 13. Testing and evaluation strategy

| Layer | Approach |
|---|---|
| Unit | Provider adapters against recorded vendor payloads. Policy, coverage, verification and canonicalisation as pure functions. |
| MCP | In-memory MCP server fixtures (the SDK's in-process client/server pairing) for discovery, list-changed refresh, timeouts and errors. |
| Graph | `ScriptedLLMProvider` (deterministic responses) + fake tools: routing, budgets, interrupt/resume, crash-resume without duplicate side effects. |
| Integration | Postgres and Redis in Docker (compose `test` profile). API contract tests with httpx. |
| Live smoke | Opt-in (`-m live`): real Ollama, real hosted provider, real search. |
| Benchmarks | `evaluation/benchmarks/*.yaml`: objective + expected entities + must-find facts with accepted values. Runner records completion, coverage, citation correctness (verified quotes ÷ citations), fact accuracy against expected values, tool success and duplicate rates, latency, tokens and cost. Same tasks, tools and scoring for every provider and model. |

## 14. Risks and mitigations

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Qwen2.5 3B too weak for planning or tool use | High | High | Deterministic tool narrowing, schema-constrained decoding, structured tool-call fallback, small focused prompts per node. Benchmark against llama3.1 8B (already installed) and the hosted model early. Role routing lets the weak model do only extraction or classification. |
| Hallucinated citations or facts | High | High | Quote verification, deterministic tables, citation post-processing, explicit gaps section. |
| Free search backends rate-limit or block | High | Medium | Pluggable search backend in the research server (DuckDuckGo for zero-key development; Tavily or Brave with a key). Result caching. Backoff. |
| JS-heavy or blocked sites | Medium | Medium | trafilatura first; optional Playwright browser MCP for specific domains; mark the source "unretrievable" and do not guess. |
| Context overflow on long runs | Medium | Medium | State holds IDs only. Per-chunk extraction. The evaluator and writer see condensed finding tables, not pages. |
| Duplicate side effects after a crash | Low | High | Idempotency keys + "outcome unknown" surfacing (§6.4). |
| LangGraph or MCP SDK API churn | Medium | Medium | Pin versions. Isolate usage in `orchestration/graph.py` and `mcp/manager.py`. Contract tests. |
| Python 3.14 on the host vs library support | Medium | Low | Standardise on Python 3.12 (installed) via `uv` locally and in Docker. |
| Scope creep (5 MCP servers, 4 providers, full UI) | High | High | Strict phase gates (§15). Each phase ends with a demoable, tested slice. |

## 15. Phase plan and exit criteria

| Phase | Deliverable | Exit criteria (tested) |
|---|---|---|
| 1 Foundation | Repo skeleton, settings, logging, FastAPI health, `LLMProvider` + Ollama + one hosted adapter, structured output, `ToolRegistry`/`ToolExecutor` with local tools, minimal tool-calling loop, CLI/endpoint to run it | Loop completes a 2-tool task on qwen2.5:3b and on the hosted model. Adapter unit tests. Usage recorded. |
| 2 MCP | `MCPClientManager` (stdio + Streamable HTTP), registry from `tools/list`, list-changed refresh, schema validation, policy, `research-server` (search + fetch) | Agent loop uses MCP-discovered tools with no tool-specific code. Policy tests (default-deny, annotation can't lower). |
| 3 Orchestration | LangGraph graph (§6), budgets, termination, parallel dispatch, in-memory checkpointer | Scripted-LLM graph tests for every route. Budget trips produce partial report. |
| 4 Research | Extraction, verification, source scoring, coverage, conflicts, report builder | Benchmark task produces a cited report. Quote-verification rate reported. |
| 5 Persistence | Postgres models + Alembic, Postgres checkpointer, Redis streams and cache, sessions, follow-up runs | Kill the process mid-run → resume → no repeated completed tasks or tool calls. |
| 6 Reliability | Approvals (API + interrupt), audit log, LangSmith, cost tracking, security controls, eval harness | Approval flow e2e. Injection test pages don't trigger writes. Benchmark report local vs hosted. |
| 7 Frontend & deploy | React workspace, SSE timeline, approvals UI, report download (MD/HTML/PDF), Dockerfiles, compose, worker split | `docker compose up` → full e2e run from the browser. |

## 16. Open questions

> Phase 1 proceeded with provisional defaults (see [ADR-0007](decisions/0007-phase-1-defaults.md)):
> Anthropic as the first hosted provider, single-token auth, Markdown and HTML reports. Search is decided in Phase 2.

1. **Hosted provider for Phase 1**: Anthropic, OpenAI or Gemini? (Whichever you have a key for. The other two
   follow in Phase 6 behind the same interface.)
2. **Search backend**: DuckDuckGo (no key, fragile and rate-limited) for development, plus Tavily or Brave for
   production? Or a keyed API from the start?
3. **Users and auth**: single local user with a dev token until Phase 7, or multi-user auth (JWT/OIDC) from the start?
4. **Report formats**: Markdown + HTML assumed. Is PDF required for v1?
