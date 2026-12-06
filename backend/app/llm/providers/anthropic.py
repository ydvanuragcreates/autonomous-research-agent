"""Anthropic adapter (hosted production provider).

Anthropic specifics handled here:
- System prompts are a top-level parameter, not a message.
- Tool calls are `tool_use` content blocks; tool results are `tool_result` blocks inside a *user*
  message. All results for one assistant turn must be in a single user message, so consecutive tool
  messages are merged.
- Structured output uses native `output_config.format` (JSON Schema); the JSON arrives as text.
  That API rejects length/count/range constraints, so they are stripped (`hosted_schema`); our
  output models use them only as decoding hints and never rely on them for validation.
- The SDK's built-in retries are disabled (`max_retries=0`): retries live in one place, the gateway.
- `temperature` is not accepted by this SDK version's Messages API, so it is not forwarded.
  `effort` from the profile options is forwarded via `output_config`.
"""

from __future__ import annotations

import json
import time
from typing import Any

import anthropic

from app.llm.errors import (
    AuthError,
    ContextLengthError,
    InvalidRequestError,
    InvalidResponseError,
    LLMError,
    LLMTimeoutError,
    ProviderUnavailableError,
    RateLimitError,
)
from app.llm.types import (
    LLMRequest,
    LLMResponse,
    Message,
    Role,
    StopReason,
    ToolCall,
    Usage,
)

_STOP_REASONS = {
    "end_turn": StopReason.END,
    "stop_sequence": StopReason.END,
    "tool_use": StopReason.TOOL_USE,
    "max_tokens": StopReason.MAX_TOKENS,
    "refusal": StopReason.REFUSAL,
}
_DEFAULT_MAX_TOKENS = 4096


_UNSUPPORTED_SCHEMA_KEYS = frozenset(
    {
        "minLength",
        "maxLength",
        "maxItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
    }
)


def hosted_schema(node: Any) -> Any:
    """Drop JSON Schema constraints the structured-output API does not accept (minItems > 1 included)."""
    if isinstance(node, dict):
        out = {k: hosted_schema(v) for k, v in node.items() if k not in _UNSUPPORTED_SCHEMA_KEYS}
        if isinstance(out.get("minItems"), int) and out["minItems"] > 1:
            out["minItems"] = 1
        return out
    if isinstance(node, list):
        return [hosted_schema(v) for v in node]
    return node


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        http_client: Any = None,  # httpx2.AsyncClient (the SDK rejects plain httpx clients)
    ) -> None:
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key, base_url=base_url, http_client=http_client, max_retries=0
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        kwargs = self._build_kwargs(request)
        started = time.perf_counter()
        try:
            message = await self._client.messages.create(**kwargs)
        except anthropic.APIError as exc:
            raise self._map_error(exc) from exc
        return self._parse_response(message, request, int((time.perf_counter() - started) * 1000))

    async def ping(self) -> bool:
        # A real API call would cost money; readiness only reports that the client is configured.
        return True

    async def aclose(self) -> None:
        await self._client.close()

    # ---- translation -------------------------------------------------------------------------

    def _build_kwargs(self, request: LLMRequest) -> dict[str, Any]:
        system, messages = self._convert_messages(request.messages)
        kwargs: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens or _DEFAULT_MAX_TOKENS,
            "messages": messages,
            "timeout": request.timeout_s,
        }
        if system:
            kwargs["system"] = system

        output_config: dict[str, Any] = {}
        if request.response_schema is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": hosted_schema(request.response_schema),
            }
        if effort := request.options.get("effort"):
            output_config["effort"] = effort
        if output_config:
            kwargs["output_config"] = output_config

        if request.tools:
            kwargs["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.parameters}
                for t in request.tools
            ]
            # The API requires tool definitions whenever history contains tool blocks, so "none"
            # is expressed as tool_choice rather than by dropping the tools.
            kwargs["tool_choice"] = {"type": request.tool_choice}
        return kwargs

    @staticmethod
    def _convert_messages(messages: list[Message]) -> tuple[str, list[dict[str, Any]]]:
        system_parts: list[str] = []
        wire: list[dict[str, Any]] = []

        def append(role: str, blocks: list[dict[str, Any]]) -> None:
            # Merge consecutive same-role messages; the API requires strict alternation and expects
            # all tool results for a turn in one user message.
            if wire and wire[-1]["role"] == role:
                wire[-1]["content"].extend(blocks)
            else:
                wire.append({"role": role, "content": blocks})

        for m in messages:
            if m.role is Role.SYSTEM:
                system_parts.append(m.content)
            elif m.role is Role.USER:
                append("user", [{"type": "text", "text": m.content}])
            elif m.role is Role.TOOL:
                block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": m.tool_call_id,
                    "content": m.content,
                }
                if m.is_error:
                    block["is_error"] = True
                append("user", [block])
            else:  # assistant
                blocks: list[dict[str, Any]] = []
                if m.content:
                    blocks.append({"type": "text", "text": m.content})
                blocks.extend(
                    {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                    for c in m.tool_calls
                )
                if not blocks:
                    blocks.append({"type": "text", "text": "(no content)"})
                append("assistant", blocks)
        return "\n\n".join(system_parts), wire

    def _parse_response(self, message: Any, request: LLMRequest, latency_ms: int) -> LLMResponse:
        texts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in message.content:
            if block.type == "text":
                texts.append(block.text)
            elif block.type == "tool_use":
                args = block.input if isinstance(block.input, dict) else {}
                error = None if isinstance(block.input, dict) else "Arguments must be a JSON object"
                tool_calls.append(
                    ToolCall(id=block.id, name=block.name, arguments=args, arguments_error=error)
                )
        text = "".join(texts)

        structured: dict[str, Any] | None = None
        if request.response_schema is not None and text:
            try:
                parsed = json.loads(text)
                structured = parsed if isinstance(parsed, dict) else None
            except ValueError:
                structured = None

        usage = message.usage
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            stop_reason=_STOP_REASONS.get(message.stop_reason or "", StopReason.OTHER),
            # Anthropic reports cache reads and writes *beside* input_tokens; our Usage counts all
            # prompt tokens in input_tokens (cost accounting prices the cached part separately).
            usage=Usage(
                input_tokens=(usage.input_tokens or 0)
                + (usage.cache_read_input_tokens or 0)
                + (getattr(usage, "cache_creation_input_tokens", None) or 0),
                output_tokens=usage.output_tokens or 0,
                cached_input_tokens=usage.cache_read_input_tokens or 0,
            ),
            provider=self.name,
            model=message.model,
            latency_ms=latency_ms,
            structured=structured,
        )

    def _map_error(self, exc: anthropic.APIError) -> LLMError:
        msg = str(exc)
        if isinstance(exc, anthropic.APITimeoutError):
            return LLMTimeoutError(msg, provider=self.name)
        if isinstance(exc, anthropic.APIConnectionError):
            return ProviderUnavailableError(msg, provider=self.name)
        if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
            return AuthError(msg, provider=self.name)
        if isinstance(exc, anthropic.RateLimitError):
            return RateLimitError(msg, provider=self.name, retry_after_s=_retry_after(exc))
        if isinstance(exc, anthropic.InternalServerError):  # 5xx incl. overloaded
            return ProviderUnavailableError(msg, provider=self.name, retry_after_s=_retry_after(exc))
        if isinstance(exc, anthropic.RequestTooLargeError) or "prompt is too long" in msg:
            return ContextLengthError(msg, provider=self.name)
        if isinstance(exc, anthropic.APIResponseValidationError):
            return InvalidResponseError(msg, provider=self.name)
        return InvalidRequestError(msg, provider=self.name)


def _retry_after(exc: anthropic.APIError) -> float | None:
    response = getattr(exc, "response", None)
    if response is None:
        return None
    value = response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None
