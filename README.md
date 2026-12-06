# Autonomous Research & Execution Agent

An MCP-based, model-independent agent that plans, researches with external tools, and produces
source-backed deliverables. Design: [docs/architecture.md](docs/architecture.md).

## Status

| Phase | Scope | State |
|---|---|---|
| 1 Foundation | Provider abstraction (Ollama, Anthropic; OpenAI added later, [ADR-0014](docs/decisions/0014-openai-provider.md)), structured output, tool registry/policy/executor, bounded agent loop, FastAPI | **Done** |
| 2 MCP infrastructure | MCP client manager (stdio + Streamable HTTP), dynamic discovery and refresh, permission resolution, research MCP server (search + SSRF-safe fetch) | **Done** |
| 3 Orchestration | LangGraph workflow (understand, clarify, plan, parallel research, replan, evaluate, report), async run executor, runs API, `research` CLI | **Done** ([ADR-0009](docs/decisions/0009-phase-3-orchestration.md)) |
| 4 Research engine | Fact extraction, quote/value/subject verification, source scoring, coverage matrix, conflict detection, code-built comparison tables, benchmark harness | **Done** ([ADR-0010](docs/decisions/0010-phase-4-research-engine.md)) |
| 5 Persistence | Postgres + Alembic (run store), Postgres checkpointer, Redis event streams and tool cache, crash recovery, sessions and follow-up runs, SSE | **Done** ([ADR-0011](docs/decisions/0011-phase-5-persistence.md)) |
| 6 Reliability | Approvals (interrupt + API), user-requested actions, write journal, append-only audit log, run metrics and cost, LangSmith tracing, injection defences and check, local-vs-hosted benchmark report | **Done**, hosted benchmark pending an API key (Anthropic or OpenAI) ([ADR-0012](docs/decisions/0012-phase-6-reliability.md)) |
| 7 Frontend & deploy | React workspace (sessions, live timeline, plan, approvals, findings, report, follow-ups), report download as MD/HTML/PDF, api/worker split, Dockerfiles and full Compose stack | **Done**, manual browser pass pending ([ADR-0013](docs/decisions/0013-phase-7-frontend-deploy.md)) |

## Quick start (Docker)

Requirements: Docker, and [Ollama](https://ollama.com) on the host with `qwen2.5:3b` pulled (or an
`ANTHROPIC_API_KEY` and `LLM_PROFILE=hosted`).

```bash
docker compose up --build        # postgres, redis, research-server, api, worker, frontend
# open http://127.0.0.1:8080     (FRONTEND_PORT=8090 docker compose up ... if 8080 is taken)
```

The api only queues runs; the worker executes them. Files the agent saves after your approval appear
in `./workspace`. If `API_TOKEN` is set, enter it under **Settings** in the app. Postgres and Redis
stay published on 127.0.0.1:55432/56379 for local development; `docker compose up -d postgres redis`
starts only those.

## Quick start (local development)

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), [Ollama](https://ollama.com) with `qwen2.5:3b` pulled.

```bash
cp .env.example .env            # optionally ANTHROPIC_API_KEY ("hosted") or OPENAI_API_KEY ("hosted-openai")
docker compose up -d            # Postgres on 127.0.0.1:55432, Redis on 127.0.0.1:56379 (optional, see below)
cd backend
uv sync
uv run python -m app.cli models

# research MCP server (separate terminal): web_search + fetch_page on http://127.0.0.1:8001/mcp
cd ../mcp-servers/research-server && uv sync && uv run research-server
uv run python -m app.cli research "Compare the free tiers of Supabase and Neon" --out report.md
uv run python -m app.cli research "Also compare their paid plans" --session <session_id>   # follow-up
uv run python -m app.cli resume <run_id>                    # continue an interrupted run
uv run python -m app.cli research "Compare ... and save the report to reports/x.md"   # asks you to approve the write
uv run python -m app.cli bench                              # score the benchmarks in evaluation/benchmarks/
uv run python -m app.cli bench --profile local --profile hosted-openai   # comparison report (report.md); or --profile hosted
uv run python -m app.cli inject-check --profile local       # real model vs prompt-injection pages, offline
uv run python -m app.cli run "What is (17*23)+4, and what time is it in Asia/Kolkata?"   # Phase 1 loop
uv run python -m app.cli run "..." --profile hosted     # needs ANTHROPIC_API_KEY
uv run uvicorn app.main:app --reload                    # API on http://localhost:8000/docs

# frontend (separate terminal; proxies /api to :8000)
cd ../frontend && npm install && npm run dev            # http://localhost:5173
```

Locally the API executes runs itself (`RUN_ROLE=inline`, the default). To try the split as in Docker:
`RUN_ROLE=api` for uvicorn plus `RUN_ROLE=worker uv run python -m app.worker` (both need
`DATABASE_URL` and `REDIS_URL`).

API: research runs are asynchronous. `POST /api/v1/runs` returns `202`. Follow progress with
`GET /api/v1/runs/{id}/stream` (Server-Sent Events, resumable with `Last-Event-ID`) or by polling
`GET /api/v1/runs/{id}/events?after=<seq>`, and read results from `GET /api/v1/runs/{id}`. Also
`POST .../clarification`, `POST .../cancel`, `GET .../report?format=md|html|pdf` and `GET .../tool-calls`
(audit). Sessions: `POST/GET /api/v1/sessions`, `GET /api/v1/sessions/{id}`, `GET .../findings`, and
`POST .../runs` for a follow-up run. Approvals: `GET /api/v1/approvals?status=pending`,
`GET /api/v1/approvals/{id}`, `POST /api/v1/approvals/{id}/decision`. Observability:
`GET /api/v1/audit` and `GET /api/v1/metrics/runs`. Plus `GET /health`, `GET /ready` (model provider,
Postgres, Redis), `GET /api/v1/models`,
`GET /api/v1/tools`, `GET /api/v1/mcp/servers`, `POST /api/v1/tools/refresh`, and the Phase 1
synchronous dev loop `POST /api/v1/agent/runs`.

**Storage.** With `DATABASE_URL` and `REDIS_URL` set (see `.env.example`), sessions, runs, findings,
reports, tool-call audit and LangGraph checkpoints live in Postgres, and run events and the per-run
tool cache in Redis. Migrations run at startup (`DB_AUTO_MIGRATE`), and runs left queued or running
by a previous process are resumed from their last checkpoint (`AUTO_RESUME_RUNS`). Without them
everything is in memory and lost on restart. Host ports 55432/56379 avoid clashing with a local or
WSL Postgres/Redis on 5432/6379; change them with `POSTGRES_PORT` / `REDIS_PORT`.

> Reports state as fact only what was verified against the page it came from (the quoted sentence is
> on the page, it states the value, and it is about the right entity). Unverified extractions are listed
> separately. Benchmark results for the local model are in ADR-0010.

**Actions and approvals.** Research never has side effects: research tasks are offered read-only
tools only, and the executor refuses any tool a task was not offered. If the objective asks for
something to be *done* ("... and save the report to reports/x.md"), the run proposes the tool calls
after the report and pauses (`awaiting_input`, `awaiting.type = "approval"`). Approved calls run
exactly as shown, once: side-effecting calls are journalled, and after a crash a call that started
without a recorded result is reported as "outcome unknown" instead of being repeated. The built-in
`workspace__save_file` tool writes only inside `AGENT_WORKSPACE_DIR`. Every decision, action, cancel
and failed login is in the append-only audit log.

MCP servers are configured in [backend/config/mcp_servers.yaml](backend/config/mcp_servers.yaml):
`research` is on by default; `filesystem` (needs Node.js and `AGENT_WORKSPACE_DIR`) and `github`
(needs `GITHUB_MCP_TOKEN`) are opt-in.

## Development

```bash
cd backend
uv run pytest                 # unit tests (no network) + integration tests (skipped without docker compose)
uv run pytest -m integration  # only the Postgres/Redis tests (uses database agent_test and Redis DB 15)
uv run alembic upgrade head   # apply migrations by hand (needs DATABASE_URL)
uv run pytest -m live         # real providers; skips any that aren't configured/reachable
uv run ruff check app tests && uv run ruff format --check app tests
uv run mypy app

cd ../frontend
npm test                      # vitest (SSE parser, event descriptions, link safety)
npm run typecheck && npm run build
```
On Windows, npm's script shims fail when the path contains `&` (as this folder's does); run the tools
through node instead: `node node_modules/vitest/vitest.mjs run`, `node node_modules/typescript/bin/tsc -b`,
`node node_modules/vite/bin/vite.js build`.

## Layout

```
backend/app/
  core/            settings, logging (with redaction), optional LangSmith tracing, service container
  llm/             provider-neutral types, gateway (routing, retries, usage/cost), structured output
    providers/     ollama.py, anthropic.py, openai.py — the only files that know vendor formats
  tools/           descriptors, registry, policy, executor (the single tool-call choke point)
    local/         first-party in-process tools (calculator, current_time, workspace save_file)
  mcp/             MCP config, client manager (supervisor per server), protocol adapters
  orchestration/   LangGraph research workflow (graph, nodes/, state, budgets, prompts) + Phase 1 loop
  execution/       run executor (roles inline/api/worker; clarification, approvals, cancel, recovery,
                   audit), records, event log, worker doorbell, run metrics
  reporting/       report export (Markdown -> safe HTML / PDF)
  worker.py        worker process entrypoint
  persistence/     SQLAlchemy models, Postgres run store, threaded Postgres checkpointer, migrations
  research/        research engine: URLs, verification, scoring, extraction, coverage, report builder
  evaluation/      benchmark definitions, scoring, runner, profile comparison, prompt-injection check
  api/             FastAPI routes
backend/config/models.yaml       model profiles, role routing, pricing
backend/config/mcp_servers.yaml  MCP servers, tool allowlists, permission overrides
backend/config/research.yaml     verification thresholds, source-scoring rules, extraction limits
backend/migrations/              Alembic migrations
docker-compose.yml               full stack (published ports bound to 127.0.0.1)
frontend/                        React + TypeScript + Tailwind "Research Intelligence" workspace (Vite; nginx in Docker; design and API mapping in docs/frontend-redesign.md)
evaluation/benchmarks/           benchmark tasks with must-find facts (results/ is git-ignored)
evaluation/injection/            prompt-injection cases for `inject-check`
mcp-servers/research-server/     our MCP server: web_search (ddgs metasearch) + fetch_page
docs/                        architecture, API design, MCP integration, ADRs
```
