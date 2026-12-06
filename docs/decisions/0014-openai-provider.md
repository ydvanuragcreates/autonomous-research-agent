# ADR-0014: OpenAI as a second hosted provider

**Status:** Accepted · 2026-12-06

## Context
Phase 6's last open exit criterion is a benchmark report comparing the local model with a hosted one.
Only Anthropic was implemented, and no Anthropic key is available; an OpenAI key is. Architecture §16
already planned further hosted providers behind the same interface.

## Decision
- **New adapter** `app/llm/providers/openai.py`, over plain `httpx` (no vendor SDK). It speaks two
  APIs:
  - the **Responses API** (`/v1/responses`) against OpenAI itself;
  - **Chat Completions** when `OPENAI_BASE_URL` points elsewhere, since that is what
    OpenAI-compatible servers implement;
  - the profile option `openai_api: responses | chat` overrides the choice.

  Nothing outside the adapter changed except the factory, the settings and the model config.
- **Why Responses** (found on the first live run): on Chat Completions, `gpt-6.2-sol` refuses
  function tools while reasoning is on ("use /v1/responses or set reasoning_effort to 'none'"), and
  it refuses `reasoning_effort: "none"` too (only low, medium, high, xhigh). Tools therefore work only
  on Responses.
- **Responses calls are sent with `store: false`**: OpenAI keeps no conversation state, and each call
  carries its full history, as with Chat Completions. Reasoning items are not carried across calls
  (our message model has no place for them), so the model re-reasons each turn: a cost, not a
  correctness issue.
- **Profile `hosted-openai`**: `gpt-6.2-sol` at $2 / $10 per million tokens ($0.10 cached), the
  same tier as the Anthropic `hosted` profile, so the comparison is like for like. More OpenAI prices
  are in `models.yaml`, from OpenAI's pricing page as of 2026-12 (short context; prompts over 272K
  tokens cost more and are not modelled).
- **Wire choices**, each documented in the module docstring:
  - `max_output_tokens` (Responses) / `max_completion_tokens` (Chat; not the deprecated `max_tokens`);
  - `temperature` only when the profile sets it, since reasoning models reject it;
  - reasoning effort comes from the profile option `reasoning_effort`; unset means the model's default;
  - JSON Schema output and function tools in non-strict mode, because strict mode needs all
    properties required and our schemas have optional ones;
  - tool arguments that are not a JSON object become `arguments_error`, never guessed values;
  - a failed tool result is prefixed `ERROR: `, since the API has no error flag.
- **Error mapping:**
  - `429 insufficient_quota` is a billing problem, so it is **not** retried (other 429s are, honouring
    `Retry-After`);
  - 401/403 map to auth errors, `context_length_exceeded` to a context error, 5xx to unavailable,
    408/504 to timeout;
  - error messages never contain the key (tested).
- **Found while doing this:** the Anthropic adapter undercounted the cost of cached prompts. Anthropic
  reports cache reads *beside* `input_tokens`, while cost accounting expects them *within* it. The
  adapter now adds cache reads and writes to `input_tokens`. Cache writes are priced as ordinary
  input, a small undercount, since Anthropic charges them at 1.25×.

## Verification
- `tests/unit/test_openai_provider.py` (mock transport) covers:
  - the Responses wire format (input items for system, user, assistant text, function calls and
    outputs; tools; `store: false`; reasoning; text format) and parsing (reasoning items skipped,
    function calls, structured output, `incomplete` with max tokens or content filter, refusal,
    `failed` status, missing output);
  - API selection by base URL and its override, and an invalid override;
  - the Chat Completions request wire format (URL, auth header, messages, tool definitions, assistant tool calls,
    tool results, response format, token parameter, temperature, reasoning effort);
  - the response: tool calls (including malformed arguments), refusal, length, usage with cached
    tokens;
  - every error mapping, retryability and `Retry-After`;
  - timeouts and connection errors;
  - the factory (no key: provider disabled) and cost arithmetic.
- The live tests (`pytest -m live`) include `hosted-openai`; they skip without a key.
- **Against the real API (2026-12-06):** both live tests pass on `gpt-6.2-sol` via Responses: the
  structured-output test, and the two-tool task (calculator and current time over two model turns).
  The first live run, on Chat Completions, failed with the tool and reasoning errors quoted above,
  which is what led to the Responses path.

## Consequences
- `bench --profile local --profile hosted-openai` gives the Phase 6 comparison.
- Chat Completions is now exercised only by unit tests and by whoever sets `OPENAI_BASE_URL`; it has
  not been run against a live compatible server.
