# ADR-0006: In-process run executor first, worker split later

**Status:** Proposed · 2026-12-05

## Context
A separate queue and worker adds infrastructure before we have a working agent. But runs are long and must
survive restarts.

## Decision
`RunExecutor` runs graphs as supervised asyncio tasks inside the API process, with a concurrency limit. All
durable state is in Postgres checkpoints and all events are in Redis, so on startup it resumes interrupted runs.
In Phase 7 the same executor moves to a `worker` container (queue: Redis-based, for example arq).

## Consequences
- An API deploy restarts in-flight runs, which resume from their last checkpoint. Acceptable before Phase 7.
- Node code does not change when the worker is split out.
