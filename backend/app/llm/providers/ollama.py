"""Ollama adapter (local development).

Talks to the Ollama HTTP API (`POST /api/chat`) directly with httpx: the API is small, and owning the
HTTP layer gives us precise timeouts and error mapping.

Ollama specifics handled here:
- Tool calls carry no id, and arguments arrive as an object (sometimes a JSON string from small
  models): ids are generated, string arguments are parsed.
- Structured output uses the `format` field with a JSON Schema (constrained decoding).
- `options.num_ctx` must be set explicitly; Ollama's default context is much smaller than what models
  support, and silently truncates the prompt when exceeded.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx

from app.llm.errors import (
    CapabilityError,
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

_PASSTHROUGH_OPTIONS = {"num_ctx", "top_p", "top_k", "seed", "repeat_penalty", "num_gpu"}


class OllamaProvider:
    name = "ollama"

    def __init__(self, base_url: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(120.0))

    async def complete(self, request: LLMRequest) -> LLMResponse:
        payload = self._build_payload(request)
        started = time.perf_counter()
        try:
            response = await self._client.post("/api/chat", json=payload, timeout=request.timeout_s)
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(f"Ollama request timed out: {exc}", provider=self.name) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailableError(
                f"Cannot reach Ollama at {self._client.base_url}: {exc}", provider=self.name
            ) from exc

        if response.status_code >= 400:
            raise self._map_error(response, request.model)

        try:
            data = response.json()
        except ValueError as exc:
            raise InvalidResponseError("Ollama returned non-JSON body", provider=self.name) from exc
        return self._parse_response(data, request, int((time.perf_counter() - started) * 1000))

    async def ping(self) -> bool:
        try:
            response = await self._client.get("/api/version", timeout=3.0)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- translation -------------------------------------------------------------------------

    def _build_payload(self, request: LLMRequest) -> dict[str, Any]:
        options: dict[str, Any] = {k: v for k, v in request.options.items() if k in _PASSTHROUGH_OPTIONS}
        if request.temperature is not None:
            options["temperature"] = request.temperature
        if request.max_tokens is not None:
            options["num_predict"] = request.max_tokens

        payload: dict[str, Any] = {
            "model": request.model,
            "messages": [self._to_wire(m) for m in request.messages],
            "stream": False,
            "options": options,
        }
        # Ollama has no tool_choice; "none" is expressed by not offering tools.
        if request.tools and request.tool_choice != "none":
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in request.tools
            ]
        if request.response_schema is not None:
            payload["format"] = request.response_schema
        return payload

    @staticmethod
    def _to_wire(message: Message) -> dict[str, Any]:
        wire: dict[str, Any] = {"role": message.role.value, "content": message.content}
        if message.role is Role.ASSISTANT and message.tool_calls:
            wire["tool_calls"] = [
                {"function": {"name": c.name, "arguments": c.arguments}} for c in message.tool_calls
            ]
        if message.role is Role.TOOL and message.name:
            wire["tool_name"] = message.name
        return wire

    def _parse_response(self, data: dict[str, Any], request: LLMRequest, latency_ms: int) -> LLMResponse:
        message = data.get("message")
        if not isinstance(message, dict):
            raise InvalidResponseError("Ollama response has no message", provider=self.name)

        text = message.get("content") or ""
        tool_calls = [self._parse_tool_call(tc) for tc in message.get("tool_calls") or []]

        structured: dict[str, Any] | None = None
        if request.response_schema is not None:
            try:
                parsed = json.loads(text)
                structured = parsed if isinstance(parsed, dict) else None
            except ValueError:
                structured = None

        done_reason = data.get("done_reason")
        if tool_calls:
            stop = StopReason.TOOL_USE
        elif done_reason == "length":
            stop = StopReason.MAX_TOKENS
        elif done_reason in (None, "stop"):
            stop = StopReason.END
        else:
            stop = StopReason.OTHER

        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            stop_reason=stop,
            usage=Usage(
                input_tokens=int(data.get("prompt_eval_count") or 0),
                output_tokens=int(data.get("eval_count") or 0),
            ),
            provider=self.name,
            model=str(data.get("model") or request.model),
            latency_ms=latency_ms,
            structured=structured,
        )

    @staticmethod
    def _parse_tool_call(raw: dict[str, Any]) -> ToolCall:
        function = raw.get("function") or {}
        name = str(function.get("name") or "")
        call_id = str(raw.get("id") or f"call_{uuid.uuid4().hex[:12]}")
        args = function.get("arguments")
        if args is None:
            return ToolCall(id=call_id, name=name, arguments={})
        if isinstance(args, dict):
            return ToolCall(id=call_id, name=name, arguments=args)
        if isinstance(args, str):
            try:
                parsed = json.loads(args) if args.strip() else {}
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                return ToolCall(id=call_id, name=name, arguments=parsed)
        return ToolCall(
            id=call_id,
            name=name,
            arguments={},
            arguments_error=f"Arguments must be a JSON object, got: {str(args)[:200]}",
        )

    def _map_error(self, response: httpx.Response, model: str) -> LLMError:
        try:
            detail = str(response.json().get("error", response.text))
        except ValueError:
            detail = response.text
        status = response.status_code
        if status == 404:
            return InvalidRequestError(
                f"Ollama model '{model}' not found (run `ollama pull {model}`): {detail}",
                provider=self.name,
            )
        if status == 400 and "does not support tools" in detail:
            return CapabilityError(f"Model '{model}' does not support tools", provider=self.name)
        if status == 429:
            return RateLimitError(detail, provider=self.name)
        if status >= 500:
            return ProviderUnavailableError(f"Ollama error {status}: {detail}", provider=self.name)
        return InvalidRequestError(f"Ollama error {status}: {detail}", provider=self.name)
