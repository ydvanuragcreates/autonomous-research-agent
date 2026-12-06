# ADR-0011: Phase 5 persistence: storage interfaces, crash recovery, sessions

**Status:** Accepted · 2026-12-06

## Context
Through Phase 4, runs, events and checkpoints lived in process memory, so a restart lost every run.
Architecture §15 sets Phase 5's scope: Postgres models with Alembic, a Postgres checkpointer, Redis
streams and cache, sessions, and follow-up runs. Its exit criterion: *kill the process mid-run →
resume → no repeated completed tasks or tool calls.*

## Decisions
- **Four storage interfaces, two implementations each.** Tests and Docker-free development use the
  memory versions; production uses Postgres and Redis. The backend is chosen by `DATABASE_URL` and
  `REDIS_URL`.

  | Interface | Memory | Durable |
  |---|---|---|
  | `RunStore` (sessions, run records, tool-call audit, results) | `MemoryRunStore` | `PostgresRunStore` (SQLAlchemy + asyncpg) |
  | LangGraph checkpointer | `InMemorySaver` | `ThreadedPostgresSaver` |
  | `EventLog` | `MemoryEventLog` | `RedisEventLog` (one stream per run) |
  | `ToolResultCache` (per run) | `MemoryToolCache` | `RedisToolCache` (`toolcache:{run}:{hash}`, TTL) |

- **The checkpointer is LangGraph's sync `PostgresSaver`, run in worker threads.** psycopg's async
  mode refuses Windows' default Proactor event loop (verified), and `AsyncPostgresSaver` depends on
  it. Switching the whole process to the selector loop would change behaviour for everything else, so
  the subclass runs each sync call in `asyncio.to_thread` over a `psycopg_pool` pool instead. The app
  tables use asyncpg, which works on both loops. Alembic uses sync psycopg.
- **Checkpoints are written with `durability="sync"`.** A finished task's writes are stored before the
  run moves on, so a hard kill loses at most the work still in flight.
- **Recovery.**
  - At startup, `RunExecutor.recover()` resumes every run the store lists as `queued` or `running`. It
    continues from the last checkpoint, or starts over if the run died before its first checkpoint.
  - A graceful shutdown does not cancel runs: they stay `running` (event `run_suspended`) and the next
    process picks them up.
  - Completed tasks are never repeated, because their writes are in the checkpoint. The task that was
    in flight re-runs, and its read-tool calls hit the per-run Redis cache.
  - The audit trail shows those calls as `cached`, so "no repeated tool calls" can be checked rather
    than assumed.
- **Every tool call is audited.** `ToolExecutor` takes an optional recorder; the executor wires it to
  `RunStore.record_invocation` with the task id. A recorder failure is logged, never raised.
- **Events.**
  - `append` stays synchronous, because nodes emit from plain callbacks. The Redis log assigns the
    sequence number immediately and writes in a background task, so Redis latency never blocks a node.
  - Stream entry ids are `{seq}-0`. That makes `?after=` and `Last-Event-ID` exclusive `XRANGE` reads.
  - After a restart, `prepare()` loads the last sequence number from the stream, so sequences stay
    contiguous across processes.
  - Streams are capped (~2000 entries) and expire after 7 days.
- **Sessions and follow-up runs.**
  - Every run belongs to a session; `POST /runs` creates one when none is given.
  - A new `recall` node (after `understand`) loads the verified findings and sources of the session's
    earlier completed runs into the state.
  - If the request has an entity × attribute matrix, `plan` skips the LLM planner and creates one task
    per cell that is missing, conflicting or weak. If everything is covered, the run goes straight to
    the report.
  - Recalled findings keep their original verification, which was checked against the page in an
    earlier run.
- **Results are stored as rows plus JSONB.** Tasks, sources, findings and reports are saved when a run
  reaches a terminal phase. Filter and join columns are real columns; the full object is in `data`.
  Saving is idempotent (replace per run). LangGraph's checkpoint tables are excluded from Alembic
  autogenerate.
- **Local infrastructure** is `docker-compose.yml` with Postgres 17.6 and Redis 7.4 (AOF on), bound to
  127.0.0.1:55432 and :56379. 5432/6379 are taken by WSL's relay on this machine.

## Verification
- **Unit tests (memory backends).**
  - Sessions: run records and results are saved; a follow-up run recalls findings and plans only the
    open cells; a fully covered follow-up runs no tasks.
  - Recovery: crash-resume across two executor instances (no completed task re-run, no tool call
    executed twice, Acme's interrupted search served as `cached`); restarting a run that died before
    its first checkpoint; cancel still means cancelled.
  - API: SSE replay with `Last-Event-ID`; the sessions API and its errors.
- **Integration tests (`tests/integration`, real Postgres and Redis).**
  - The store's round-trip, idempotency and recall contracts.
  - Redis event sequencing across instances, and the Redis cache with its TTL.
  - The same crash-resume scenario on `ThreadedPostgresSaver` + `PostgresRunStore` + Redis.
  - They use a dedicated `agent_test` database (truncated per test) and Redis DB 15, and are skipped
    when Docker is down.
- **Live run:** see "Live kill-and-resume" below.

## Live kill-and-resume
The process was hard-killed (TerminateProcess, no shutdown hooks) and restarted against the same
Postgres and Redis (2026-12-06).

**qwen2.5:3b run: not completed.** Ollama could not load the model: "out-of-memory during startup",
with 1.4 GB of 16 GB free while Docker Desktop's VM held 3 GB. The run failed at `understand` and was
correctly recorded as `failed`. The live-model version of this check still has to be repeated when
memory allows.

**Scripted LLM, real processes and storage.** The real API process was started with a scripted LLM
and fake web tools. Acme's steps were slowed so the kill landed mid-task.

| Kill point | Completed tasks restarted | Tool calls executed twice | Cached on resume | Event seqs contiguous | Result |
|---|---|---|---|---|---|
| Globex done, Acme before its first tool call | none | none | 0 | yes | completed, 4/4 findings verified |
| Globex done, Acme after its search | none | none | 1 (Acme's search) | yes | completed, 4/4 findings verified |

The exit criterion is met on real storage with a real process kill.

## Consequences and known limits
- **The in-flight task's LLM calls are repeated after a crash**, and with them their tokens and cost.
  Only tool results are cached. Caching LLM responses per task would remove this, but replaying a
  stochastic model's earlier answer needs care. Deferred.
- **Recall trusts earlier verification.** Pages can change after a finding was verified. Re-checking
  recalled findings older than N days is a Phase 6 candidate.
- **Usage counters of the interrupted task's partial work are lost** (they were never checkpointed),
  so a recovered run's cost is a slight undercount.
- **SSE polls the event log** every 0.5 s instead of blocking on `XREAD`. This is simpler, and works
  identically for both backends; revisit if many clients stream at once.
- The event names are still the Phase 3 ones (`task_completed`), not the dotted names in
  `api-design.md`. That rename belongs with the frontend (Phase 7).
- `/ready` does not yet check Postgres and Redis (Phase 6, reliability).
