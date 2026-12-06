# ADR-0003: Own thin LLM provider abstraction instead of LangChain chat models

**Status:** Proposed · 2026-12-05

## Context
We need identical behaviour across Ollama, OpenAI, Anthropic and Gemini: normalised tool calls, structured
output with fallback, exact token and cost accounting, typed errors and capability flags. LangGraph does not
require LangChain chat models.

## Decision
Define an `LLMProvider` protocol and internal types (`Message`, `ToolSpec`, `ToolCall`, `LLMResponse`,
`Usage`, `ModelCapabilities`). Write one adapter per vendor using its official SDK (or HTTP for Ollama).
Use LangChain only for utilities where it saves real work.

## Consequences
- About 150–250 lines per adapter to maintain, with contract tests on recorded payloads.
- Full control over retries, usage, schema sanitising and the structured-output strategy.
- LangSmith tracing still works through `@traceable` on the gateway.
