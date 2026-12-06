# ADR-0013: Phase 7 frontend and deployment: React workspace, report export, api/worker split, Compose

**Status:** Accepted · 2026-12-06

## Context
Architecture §15 sets Phase 7's scope: React workspace, SSE timeline, approvals UI, report download
(MD/HTML/PDF), Dockerfiles, compose, worker split. Exit criterion: *`docker compose up` → full e2e run
from the browser.*

Until now the api process also executed runs (`RunExecutor` tasks, ADR-0006). §3 planned to move
execution into a worker container "without code changes in nodes": events already go through Redis
Streams and state through Postgres checkpoints.

## Decisions

### Worker split: the run row is the queue, Redis is only a doorbell
- `RunExecutor` gets a role (`RUN_ROLE`): `inline` (as before: tests, CLI, single process), `api`
  (accepts commands, executes nothing) and `worker` (executes; `python -m app.worker`).
- The api writes every command into the run row, atomically:
  - start: the row is created `queued`;
  - clarification answer or last approval decision: `queue_run` moves the run from
    `awaiting_input` to `queued` and stores the resume value in `runs.resume`;
  - cancel: `request_cancel` sets `runs.cancel_requested`.

  The api then rings a doorbell (`LPUSH runs:wake`). The worker's loop carries out cancel requests,
  then launches every queued run and every `running` run that no task of its own drives (a previous
  worker died), then sleeps until rung or for `WORKER_POLL_S`.
- Why not a Redis queue: a lost message would lose work, and acknowledgements would need their own
  recovery. With the row as the queue, a lost ring only delays work until the next poll, and a worker
  crash at any point is recovered from Postgres: it is the Phase 5 recovery path, now run
  continuously.
- `save_run` never writes `resume` or `cancel_requested`. They have their own atomic updates, so a
  worker saving a stale copy of a run cannot erase a request (tested on Postgres).
- **Resume values are tagged with the interrupt they answer.** The api stores
  `{"value": ..., "interrupt_id": ...}`, taken from the `awaiting` it showed the user. The worker
  applies the value only if the checkpoint's pending interrupt has that id. Otherwise it continues
  without a value, so a run that crashed between two interrupts cannot apply a clarification answer
  to an approval. The value is cleared once the graph has moved past the interrupt.
- **One event sequence across processes.** The api and the worker both append to a run's event stream.
  The sequence number is now assigned in Redis by a Lua script (`INCR run:{id}:seq`, then `XADD` with
  that id). Before, each process counted on its own, so two writers could collide. Tested with two
  log instances interleaving.
- The api never caches run records (the worker changes them), and in `api` role `wait()` polls the
  store.
- Migration `0003` adds `runs.resume` and `runs.cancel_requested`.

### Report export
- `GET /runs/{id}/report?format=md|html|pdf` (`markdown-it-py`, `fpdf2`: pure Python, no browser or
  system libraries).
- The report text comes from web content, so the export treats it as hostile:
  - raw HTML is escaped;
  - **images are never rendered**: an injected `![](https://evil/...)` would make the PDF renderer
    fetch the URL, or be a tracking beacon in the reader's browser;
  - links keep markdown-it's scheme check (no `javascript:`, `data:`, `file:`) and get
    `rel="noopener noreferrer nofollow"`;
  - the HTML file carries a CSP that forbids scripts, remote styles and images;
  - responses are `nosniff` attachments.
- PDF needs a Unicode TrueType font. The image installs DejaVu, Windows has Arial, and
  `REPORT_PDF_FONT_DIR` can point at one. Without one, the PDF falls back to a core font, replaces
  non-Latin-1 characters, and says so on page one.

### Frontend (`frontend/`: Vite, React 19, TypeScript, Tailwind 4)
- **Layout.**
  - Sidebar: sessions with their runs.
  - New-research form: objective, model profile, limits, clarification on/off.
  - Run view: phase and usage header, plan by round, live timeline, an Actions panel, and tabs for
    report, findings (with the coverage matrix), sources and the tool-call inspector.
  - Follow-up question box once a run completes.
- **Approvals.** A global approvals inbox in the header, plus approval cards on the run itself.
  - A card shows the exact tool and arguments that will run (values under secret-looking keys
    masked), the reason approval is needed, and Approve / Reject with an optional reason.
  - Clarifications are answered inline.
- **Live updates.**
  - `EventSource` cannot send an `Authorization` header, so the stream is read with `fetch` and
    parsed by a small SSE parser (unit-tested). It resumes from the last sequence number.
  - The server ends the stream when the run finishes or waits for input. While a run waits, the view
    polls it (a decision may come from another tab or the CLI) and reopens the stream when it moves.
  - The details view is refetched, debounced, on events that change it.
- **Untrusted content in the browser.**
  - react-markdown renders the report without raw HTML.
  - Links are http(s) only, open with `noopener noreferrer nofollow`, and the page sends no referrer.
  - Images are replaced by their alt text.
  - Tool arguments are shown as JSON text.
- **Same origin only.** The Vite dev server and nginx proxy `/api`, `/health` and `/ready` to the
  API, so there is no CORS and the bearer token never goes to another origin. The token (optional in
  development) is kept in `sessionStorage`.
- Event names stay as they are (`approval_requested`, not the dotted names in an early draft of
  `api-design.md`). The rename would break the CLI and tests for no gain; the doc now lists the real
  names.

### Docker and Compose
- **Images.**
  - One backend image, used by both `api` and `worker`.
  - `research-server`.
  - `frontend`: a Node build stage, then nginx.
  - Python images use `uv sync --frozen --no-dev` from the lock files, run as a non-root user, and
    contain no `.env`.
- **`docker compose up --build`** starts postgres, redis, research-server, api, worker and frontend.
  - Only the frontend (`127.0.0.1:8080`), Postgres and Redis (`127.0.0.1`, for development and
    integration tests) are published. The api is reachable only through nginx.
  - The api applies migrations; the worker starts after the api is healthy, with
    `DB_AUTO_MIGRATE=false`, so the two never race.
- **Configuration.**
  - The model stays on the host. Containers reach Ollama at `host.docker.internal`, via
    `DOCKER_OLLAMA_BASE_URL`, a separate variable because `.env`'s `OLLAMA_BASE_URL` is `localhost`.
  - Approved files land in `./workspace`, bind-mounted into the worker.
- **Security fixes found while writing this.**
  - Compose passes unset secrets as empty strings, and `API_TOKEN=""` used to count as *set*: the
    API stayed open, and production mode would start. Empty strings now mean unset for every secret
    and optional setting (tested).
  - The MCP SDK turns its DNS-rebinding check off when the server binds `0.0.0.0`, as it must in a
    container. The research server now takes `RESEARCH_ALLOWED_HOSTS`, and Compose sets it.

## Verification
- **Split, in memory** (`tests/unit/test_worker_split.py`), with an api executor and a worker executor
  sharing only store, checkpointer, event log and doorbell:
  - a queued run completes in the worker, and the api never creates a task;
  - an approval decided on the api resumes the run on the worker (one decision only; the file is
    written once);
  - a clarification is answered across the split;
  - a cancel stops a running run, and a cancel while awaiting approval expires the approval; the
    resumed run is not cancelled again by the old request;
  - a second worker recovers a run the first left mid-flight;
  - a resume value tagged with another interrupt is ignored.
- **On real Postgres and Redis** (`tests/integration`):
  - api and worker run with the Redis doorbell and a 30 s poll, so the run is driven by the ring;
  - two event-log instances interleave into one gap-free sequence;
  - the queue fields survive a stale `save_run`;
  - the doorbell waits 7 s, past the client's 5 s socket timeout, without error.
- **Export** (`tests/unit/test_export.py`):
  - hostile Markdown (`<script>`, raw `<img onerror>`, a Markdown image, `javascript:` and `file:`
    links) gives HTML with none of them live, plus a CSP;
  - the PDF has no image objects, with and without a Unicode font;
  - API downloads work in all three formats, and other formats get 422.
- **Frontend.** Vitest covers the SSE parser (chunk splits, CRLF, keep-alives, multi-line data, the
  end event), event descriptions and the link scheme filter. `tsc` (strict) is clean and
  `vite build` succeeds.
- **Totals.** 231 backend tests (4 live deselected), 37 research-server tests and 7 frontend tests
  pass; ruff, format and mypy (81 files) are clean.
- **`docker compose up` end to end (2026-12-06).**
  - All three images built, and the full stack started. `/ready` through nginx reported llm (Ollama
    on the host via `host.docker.internal`), postgres and redis all ok. The worker connected to the
    research MCP server by service name, with the host allowlist on.
  - **Found and fixed on the live stack:** the worker logged `TimeoutError` on every wait, because
    BLPOP blocked exactly as long as redis-py's default socket timeout. It now blocks in 2 s slices
    (regression test above).
  - Then, through nginx on the published port, with the same requests the frontend makes (start run,
    SSE stream, approvals list, decision, run detail, tool calls, downloads), with qwen2.5:3b, 1 round
    and 12 tool calls. Objective: *"Compare the licenses of the SQLite and DuckDB databases and save
    the report to reports/sqlite-duckdb.md"*. Results:
    - queued on the api; executed by the worker;
    - the SSE stream through nginx was unbuffered: 45 events in order;
    - 5 tasks; 3 findings, all verified; report written (partial, because of the small budget);
    - paused with one approval showing the exact call (`overwrite: true` visible), approved over
      HTTP, resumed on the worker; `action_executed: succeeded`; the file appeared in `./workspace`;
    - MD, HTML and PDF downloads all returned 200;
    - about 2 minutes, 25 model calls.
  - **Not done here: clicking through the UI in a browser.** No browser automation was available in
    this session, so the React app was verified by type-checking, unit tests, a production build
    served by nginx (index 200), and the HTTP flow above. A manual pass in a browser is still owed.
- **Report quality on this run was weak:** the report says DuckDB's license was not found. With 1
  round and 12 tool calls, several searches failed (ddgs is rate-limited and unofficial), and qwen
  did not recover. The pipeline behaved correctly by not stating unverified facts. This is a
  model, budget and search-quality issue, not a Phase 7 one.
- Port 8080 was taken by another project on this machine; the run used `FRONTEND_PORT=8090`.
- **Found later on the live stack:** after `docker compose build api && up -d` recreated the api
  container, nginx returned 502. It had resolved `api` once at startup and kept the old IP. nginx now
  resolves it through Docker's DNS (`resolver 127.0.0.11`, with the upstream in a variable). Checked by
  force-recreating the api: the frontend reached it without a restart.

## Consequences and known limits
- **One worker.**
  - Runs are not leased, so two workers would both launch the same queued run. Scaling out needs a
    lease column (`claimed_by`, `claimed_until`) and a claim with `UPDATE ... RETURNING`.
  - `MAX_CONCURRENT_RUNS` bounds the one worker.
- **Two api replicas** could both resume a run whose two approvals were decided at the same moment.
  The worker launches it once (it skips active runs), but the second resume value would be stored
  for nothing. Single api for now.
- **A cancel waits for the worker.** If the worker is down, the run stays `cancel_requested` until it
  comes back.
- No user accounts: one bearer token (or none in development), as before (architecture §16).
- PDF layout is basic (fpdf2's HTML subset): headings, lists, tables, code, quotes; long tables are
  not split nicely.
