# Autonomous Research & Execution Agent

Give it a research question. It plans the work, searches the web, reads the pages, checks every fact
against its source, and writes a report. If you ask it to *do* something (for example "save the report to
a file"), it asks for your approval first.

```
"Compare the free tiers of Supabase and Neon"
        │
        ▼
 understand ─▶ plan ─▶ research (in parallel) ─▶ evaluate ─▶ report ─▶ actions (with approval)
                 ▲                                   │
                 └──────── replan if gaps ───────────┘
```

**Highlights**

- **Verified facts only.** A fact is reported as true only if the quoted sentence is really on the page,
  states the value, and is about the right thing. Everything else is listed separately as unverified.
- **Works with any model.** Runs locally with Ollama (`qwen2.5:3b`), or with Anthropic or OpenAI. Switching
  is a config change.
- **Tools via MCP.** Web search and page fetching come from an MCP server; more servers (filesystem,
  GitHub) can be plugged in from a YAML file.
- **Safe by default.** Research is read-only. Anything with side effects needs your approval, runs once,
  and is written to an append-only audit log. Page content is treated as untrusted (prompt-injection defences).
- **Survives restarts.** Runs are checkpointed in Postgres and resume after a crash.
- **Live web workspace.** Watch tasks, tool calls and findings as they happen, then export the report as
  Markdown, HTML or PDF.

## Tech stack

| Part | Built with |
|---|---|
| Backend API | Python 3.12, FastAPI |
| Agent workflow | LangGraph |
| Tools | Model Context Protocol (MCP) |
| Models | Ollama, Anthropic, OpenAI (behind one provider interface) |
| Storage | Postgres (runs, checkpoints, audit), Redis (live events, cache) |
| Frontend | React, TypeScript, Tailwind |
| Deployment | Docker Compose |

## Quick start (Docker)

You need [Docker](https://www.docker.com/) and [Ollama](https://ollama.com) running on your machine.

```bash
ollama pull qwen2.5:3b
git clone https://github.com/ydvanuragcreates/autonomous-research-agent.git
cd autonomous-research-agent
cp .env.example .env          # set API_TOKEN to any secret string
docker compose up --build
```

Open **http://127.0.0.1:8080** and paste your `API_TOKEN` when the app asks for it.
If port 8080 is taken, set `FRONTEND_PORT=8090` in `.env`.

**Using a hosted model instead of Ollama:** put `OPENAI_API_KEY` (or `ANTHROPIC_API_KEY`) in `.env` and set
`LLM_PROFILE=hosted-openai` (or `hosted`).

Files the agent saves (after your approval) appear in `./workspace`.

## Using the app

1. **Start research.** Type an objective, pick a depth (Quick, Standard, Deep) and a model.
2. **Watch it work.** The run page shows the current stage, each task, every tool call and live costs.
3. **Answer questions.** If the objective is unclear, the agent asks before it plans.
4. **Read the results.** Sources, verified findings, a comparison table, conflicts and gaps, and the final report.
5. **Approve actions.** Requested actions wait in **Approvals**, showing the exact tool, arguments and risk level.
6. **Follow up.** Ask a follow-up question; it reuses what the session already found.

A **technical inspector** (off by default, turn it on in Settings) shows the model, MCP servers, tool
calls, audit trail and raw events.

## Command line

Everything also works without the web app:

```bash
cd backend && uv sync
uv run python -m app.cli research "Compare the free tiers of Supabase and Neon" --out report.md
uv run python -m app.cli research "Also compare their paid plans" --session <session_id>
uv run python -m app.cli resume <run_id>          # continue an interrupted run
uv run python -m app.cli bench                    # run the benchmarks
uv run python -m app.cli inject-check --profile local   # test against prompt-injection pages
```

## Local development

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), Node.js, Ollama.

```bash
cp .env.example .env
docker compose up -d postgres redis              # optional; without them, state is in memory

# terminal 1: research MCP server (web_search + fetch_page)
cd mcp-servers/research-server && uv sync && uv run research-server

# terminal 2: API on http://localhost:8000/docs
cd backend && uv sync && uv run uvicorn app.main:app --reload

# terminal 3: frontend on http://localhost:5173
cd frontend && npm install && npm run dev
```

### Tests

```bash
cd backend
uv run pytest                 # unit + integration (integration skipped without Postgres/Redis)
uv run pytest -m live         # real model providers, if configured
uv run ruff check app tests && uv run mypy app

cd ../frontend
npm test && npm run typecheck && npm run build
```

> On Windows, npm scripts break if the folder path contains `&`. Run the tools through node instead, e.g.
> `node node_modules/vitest/vitest.mjs run`.

## Configuration

| File | What it controls |
|---|---|
| `.env` | API token, model profile, API keys, database URLs, limits (see `.env.example`) |
| `backend/config/models.yaml` | Model profiles (`local`, `hosted`, `hosted-openai`), routing, pricing |
| `backend/config/mcp_servers.yaml` | MCP servers, tool allowlists, permissions |
| `backend/config/research.yaml` | Verification thresholds, source scoring, extraction limits |

## API

The API is asynchronous: `POST /api/v1/runs` returns `202`, and you follow progress over Server-Sent Events
at `GET /api/v1/runs/{id}/stream`. Full interactive docs are at `/docs` when the API is running.
The main groups are runs, sessions, approvals, tools and MCP servers, audit and metrics. Details:
[docs/api-design.md](docs/api-design.md).

## Project structure

```
backend/
  app/
    api/            FastAPI routes
    orchestration/  LangGraph workflow (understand, plan, research, evaluate, report)
    research/       fact extraction, verification, source scoring, coverage, report builder
    llm/            provider-neutral model gateway; providers/ (ollama, anthropic, openai)
    mcp/            MCP client manager and tool discovery
    tools/          tool registry, permission policy, the single tool executor
    execution/      run executor, approvals, audit, events, worker
    persistence/    Postgres models, checkpointer, migrations
    evaluation/     benchmarks and prompt-injection checks
  config/           models, MCP servers, research settings
  tests/
frontend/           React workspace (served by nginx in Docker)
mcp-servers/research-server/   the web search + page fetch MCP server
evaluation/         benchmark tasks and injection test cases
docs/               architecture, API, MCP integration, design decisions
```

## Documentation

- [Architecture](docs/architecture.md): how the pieces fit together
- [MCP integration](docs/mcp-integration.md)
- [Frontend design](docs/frontend-redesign.md): what each screen shows and where its data comes from
- [Design decisions](docs/decisions/): one short record per major decision (ADR-0001 to ADR-0014)

## Status

All seven build phases are complete and tested (backend: 249 tests; frontend: type-checked, built and
unit-tested). Still open:

- a benchmark comparing the local model with a hosted one;
- a full manual pass of the web app in a browser.

## License

[MIT](LICENSE)
