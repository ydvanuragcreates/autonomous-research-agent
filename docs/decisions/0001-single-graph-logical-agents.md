# ADR-0001: One LangGraph workflow with logical agent nodes

**Status:** Proposed · 2026-12-05

## Context
The brief lists seven agent roles. Running them as independent autonomous agents (each with its own loop
and messages) multiplies LLM calls, makes termination hard to reason about, and spreads state across agents.

## Decision
Implement the roles as nodes (and one research subgraph) in a single LangGraph `StateGraph` with typed state,
conditional edges and a Postgres checkpointer. Parallelism comes from `Send` fan-out over independent plan tasks.

## Consequences
- One place to enforce budgets, termination and checkpoints. Easy to test with a scripted LLM.
- A role becomes a separate agent only if benchmarks show a measurable gain (for example, a separately
  prompted critic model).
