# Architecture Decision Records

| ADR | Title | Status |
|-----|-------|--------|
| [0001](0001-single-graph-logical-agents.md) | One LangGraph workflow with logical agent nodes | Proposed |
| [0002](0002-deterministic-evidence-pipeline.md) | Deterministic evidence pipeline around the LLM | Proposed |
| [0003](0003-own-llm-provider-abstraction.md) | Own thin LLM provider abstraction instead of LangChain chat models | Proposed |
| [0004](0004-single-tool-execution-choke-point.md) | All tool calls go through one ToolExecutor; default-deny policy | Proposed |
| [0005](0005-sse-redis-streams.md) | SSE over Redis Streams for run events | Proposed |
| [0006](0006-in-process-executor-first.md) | In-process run executor first, worker split later | Proposed |
| [0007](0007-phase-1-defaults.md) | Phase 1 defaults and provider findings | Accepted (provisional) |
| [0008](0008-mcp-sdk-2-and-research-server.md) | MCP SDK 2.x, change detection, and the research server | Accepted |
| [0009](0009-phase-3-orchestration.md) | Phase 3 orchestration: deterministic control flow around LLM nodes | Accepted |
| [0010](0010-phase-4-research-engine.md) | Phase 4 research engine: verified findings, coverage, and benchmarks | Accepted |
| [0011](0011-phase-5-persistence.md) | Phase 5 persistence: storage interfaces, crash recovery, sessions | Accepted |
| [0012](0012-phase-6-reliability.md) | Phase 6 reliability: approvals, actions, audit, metrics, tracing, injection defences | Accepted |
| [0013](0013-phase-7-frontend-deploy.md) | Phase 7: React workspace, report export, api/worker split, Docker Compose | Accepted |
| [0014](0014-openai-provider.md) | OpenAI as a second hosted provider (Chat Completions adapter) | Accepted |

Format: Context, Decision, Consequences. Superseded ADRs are kept and marked as such.
