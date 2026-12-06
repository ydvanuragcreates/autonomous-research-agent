# ADR-0007: Phase 1 defaults and provider findings

**Status:** Accepted (provisional) · 2026-12-05

## Context
Phase 1 started before the open questions in architecture §16 were answered.

## Decision
- **First hosted provider: Anthropic** (profile `hosted`). OpenAI and Gemini adapters follow behind
  the same `LLMProvider` interface. Changing the default hosted provider is a config change.
- **Auth: single bearer token** (`API_TOKEN`); production refuses to start without it.
- **Hosted prices are not hard-coded.** A model without an entry in `config/models.yaml` reports
  cost as *unknown*, never as zero.

## Findings recorded during implementation
- The Anthropic Python SDK 2.x uses `httpx2` (custom HTTP clients must be `httpx2` objects), has no
  `temperature` parameter on `messages.create`, and offers native structured output via
  `output_config.format`. The adapter uses native structured output and ignores `temperature`.
- qwen2.5:3b handles simple multi-tool calls correctly (parallel calls in one turn), but made a wrong
  semantic choice in a simple classification. This is early evidence for role routing and for the
  benchmark suite in Phase 6.
- Loading a second Ollama model while another is resident can fail with an out-of-memory 500. That is
  mapped to `ProviderUnavailableError` and retried; it succeeded on retry once the first model was unloaded.
