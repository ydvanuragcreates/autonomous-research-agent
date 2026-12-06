# ADR-0005: SSE over Redis Streams for run events

**Status:** Proposed · 2026-12-05

## Context
The UI needs live, server-to-client progress. User actions (approve, cancel, clarify) are infrequent commands.

## Decision
Use Server-Sent Events for progress and REST for commands. Events are written to a Redis Stream per run.
SSE handlers read from the stream, so `Last-Event-ID` reconnects replay what was missed, and API and worker
processes are decoupled.

## Consequences
- Simpler than WebSockets (plain HTTP, built-in browser reconnect).
- Event history beyond the stream TTL comes from Postgres (`tool_invocations`, `plan_tasks`, `findings`), not the stream.
