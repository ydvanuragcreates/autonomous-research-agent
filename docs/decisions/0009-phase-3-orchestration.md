# ADR-0009: Phase 3 orchestration: deterministic control flow around LLM nodes

**Status:** Accepted · 2026-12-05

## Context
Phase 3 replaces the Phase 1 single loop with a multi-step research workflow (ADR-0001). Phase 1 and 2
live runs showed that small local models (qwen2.5:3b, llama3.1 8B) skip fetching pages despite
instructions, emit loosely typed arguments, and drift on long structured outputs. Control flow therefore
cannot depend on the model following instructions.

## Decisions
- **One LangGraph `StateGraph`.** Nodes: `understand → (clarify) → plan → schedule ⇄ research_task ⇄
  replan → evaluate → report`. `schedule` fans out ready tasks with `Send`, bounded by
  `max_parallel_tasks`. All routing functions are plain code; the LLM never picks the next node.
- **Planner output is validated, not trusted.** In `build_plan`:
  - Ids are rewritten to `r{round}-{slug}`, and duplicates and blanks are dropped.
  - Dependency cycles are broken, and the task cap counts accepted tasks.
  - A `discover` task is enforced when entities must be found. When the user named entities, a
    discover task is converted to research.
  - If the plan is unusable, a deterministic fallback plan is used.
- **Replanning is deterministic.**
  - Entity expansion creates one research task per discovered entity, keeping only names that appear in
    the discovery notes.
  - Gap filling retries a failed task once, unblocks its dependents, and adds at most three gap tasks
    from the evaluator.
  - Both are bounded by `max_rounds` and `max_total_tasks`.
- **Evidence gate.** A research task that cited only search snippets gets one nudge listing candidate
  URLs to fetch. Its evidence level (`pages`, `snippets_only`, `none`) is recorded and surfaces in the
  evaluation and the report's Limitations section.
- **Clarification is its own node,** calling `interrupt()`. It runs only when
  `allow_clarification=true` and only once. The node has no side effects before the interrupt (apart
  from an idempotent event), so the LangGraph resume re-run is safe.
- **One tool budget per run,** shared by parallel branches through `GraphDeps.resources(run_id)`, along
  with the tool-result cache. Budgets cover rounds, tasks, tool calls, tokens, cost, and wall time.
  Reaching a limit sets `stop_reason` and goes to `report`: the run ends with a partial report, not a
  failure.
- **Report post-processing in code.**
  - Before the LLM sees the notes, URLs in them are replaced with `[n]`.
  - Afterwards, citation markers are validated, and invalid ones are removed with a warning.
  - The Sources, Limitations, and generation-notes sections are appended by code.
  - A report with no valid inline citations lists its sources as "consulted (not cited inline)" and
    says so. Citations of snippet-only sources are flagged as unconfirmed.
- **Structured outputs carry schema-only length and count bounds** (`maxLength`, `maxItems`). They are
  not validated by Pydantic. Ollama's grammar-constrained decoding enforces them;
  `AnthropicProvider.hosted_schema` strips them because that API rejects them.
- **Run execution** (ADR-0006): `RunExecutor` drives graphs as asyncio tasks under a concurrency
  semaphore.
  - It records sequenced events, which clients poll in Phase 3; SSE comes in Phase 5.
  - It resumes clarifications with `Command(resume=)` and supports cancellation.
  - `resume_interrupted` continues from the last checkpoint without redoing completed tasks; a test
    covers this.
  - Checkpoints use `InMemorySaver` with an explicit msgpack allowlist built from the state module
    (`checkpoint_serde`). A type missing from the list then fails in tests rather than silently
    deserialising differently. Postgres checkpoints arrive in Phase 5.

## Live findings (qwen2.5:3b, research server with ddgs, 2026-12-05)
- **Run 1** (named-entity comparison). Completed in about 2.5 minutes: 26 LLM calls, 9 tool calls, 4 of
  6 tasks with fetched pages. Two problems:
  - The evaluator's structured output failed twice. The model wrote one string until the 1024-token
    limit truncated the JSON (reproduced 3 of 3). Adding schema bounds fixed it: 3 of 3 valid, about
    9 s each.
  - The report had no inline citations; this is now flagged.
- **Run 2** (discovery). Completed in two rounds: 37 LLM calls, 16 tool calls.
  - Discovery found nothing because ddgs returned "No results found" for most queries, including
    simple ones. A direct probe confirmed this is backend flakiness (see ADR-0008).
  - The evaluator worked and the gap round ran.
  - The report contained **factual errors** in its comparison table (wrong implementation languages
    and licence), citing search snippets only.

## Consequences
- The workflow is robust in control terms. Every failure path (planner, evaluator, a task, a budget,
  report writing) ends in a report that states its limits. Unit tests cover these paths.
- **Report accuracy with a 3B model is not acceptable for unsupervised use.** The guardrails disclose
  weak evidence but do not prevent a confident, wrong synthesis.
  - Phase 4 implements ADR-0002: structured findings with quotes verified against fetched text, and
    comparison tables built in code from verified findings only.
  - Until then, reports from the local profile should be treated as drafts.
- A keyed search backend (Tavily or Brave) is needed before discovery-type research is dependable.
