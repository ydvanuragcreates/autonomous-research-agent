"""OpenAI adapter over plain httpx: the Responses API, or Chat Completions for compatible servers.

Which API:
- **Responses** (`/v1/responses`) is used for OpenAI itself. It is the only one that lets current
  reasoning models (gpt-6.2-sol) call function tools: on Chat Completions they refuse tools while
  reasoning is on and also refuse `reasoning_effort: "none"` (both seen live, ADR-0014).
- **Chat Completions** (`/v1/chat/completions`) is used when `OPENAI_BASE_URL` points elsewhere,
  because that is the wire format OpenAI-compatible servers implement.
- The profile option `openai_api: responses | chat` overrides the choice.

Why no SDK: plain httpx keeps the adapter small and the tests on a mock transport.

Specifics handled here, for both APIs:
- Tool-call arguments arrive as a JSON *string*; they are parsed here, and a string that is not a
  JSON object becomes `arguments_error`, never guessed arguments.
- Tool results have no error flag, so failed results are prefixed with "ERROR: " for the model.
- Function tools and structured output are sent non-strict: strict mode requires every property to
  be required and `additionalProperties: false`, which our schemas do not follow. Output is validated
  by our own structured-output layer anyway.
- `temperature` is sent only when the profile sets it (reasoning models accept only the default).
  `reasoning_effort` comes from the profile options.
- Reported input tokens already include cached tokens, which is what cost accounting expects.
- Responses calls are sent with `store: false`: OpenAI keeps no copy of the conversation, and every
  call carries its full history (as with Chat Completions). Reasoning items are not carried between
  calls, so the model re-reasons each turn.
- No retries here (the gateway retries). `429 insufficient_quota` is not retryable: it is billing.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Literal

import httpx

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
from app.llm.types import LLMRequest, LLMResponse, Message, Role, StopReason, ToolCall, Usage

DEFAULT_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_MAX_TOKENS = 4096
_CHAT_STOP_REASONS = {
    "stop": StopReason.END,
    "tool_calls": StopReason.TOOL_USE,
    "function_call": StopReason.TOOL_USE,
    "length": StopReason.MAX_TOKENS,
    "content_filter": StopReason.REFUSAL,
}
_INCOMPLETE_REASONS = {"max_output_tokens": StopReason.MAX_TOKENS, "content_filter": StopReason.REFUSAL}
_SCHEMA_NAME = re.compile(r"[^a-zA-Z0-9_-]")

Api = Literal["responses", "chat"]


class OpenAIProvider:
    name = "openai"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._default_api: Api = "responses" if self._base_url == DEFAULT_BASE_URL else "chat"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._client = http_client or httpx.AsyncClient()

    def _api(self, request: LLMRequest) -> Api:
        chosen = request.options.get("openai_api", self._default_api)
        if chosen not in ("responses", "chat"):
            raise InvalidRequestError(
                f"openai_api must be 'responses' or 'chat', not {chosen!r}", provider=self.name
            )
        return chosen  # type: ignore[no-any-return]

    async def complete(self, request: LLMRequest) -> LLMResponse:
        api = self._api(request)
        if api == "responses":
            path, body = "responses", self._responses_body(request)
        else:
            path, body = "chat/completions", self._chat_body(request)
        started = time.perf_counter()
        try:
            resp = await self._client.post(
                f"{self._base_url}/{path}", json=body, headers=self._headers, timeout=request.timeout_s
            )
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(f"OpenAI request timed out: {exc}", provider=self.name) from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(f"OpenAI unreachable: {exc}", provider=self.name) from exc
        if resp.status_code >= 400:
            raise self._map_error(resp)
        try:
            data = resp.json()
        except ValueError as exc:
            raise InvalidResponseError("OpenAI returned a non-JSON body", provider=self.name) from exc
        if not isinstance(data, dict):
            raise InvalidResponseError("OpenAI returned an unexpected body", provider=self.name)
        latency_ms = int((time.perf_counter() - started) * 1000)
        if api == "responses":
            return self._parse_responses(data, request, latency_ms)
        return self._parse_chat(data, request, latency_ms)

    async def ping(self) -> bool:
        # A real call would cost money; readiness only reports that the client is configured.
        return True

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- Responses API -----------------------------------------------------------------------

    def _responses_body(self, request: LLMRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "input": [item for m in request.messages for item in self._response_items(m)],
            "max_output_tokens": request.max_tokens or _DEFAULT_MAX_TOKENS,
            "store": False,
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if effort := request.options.get("reasoning_effort"):
            body["reasoning"] = {"effort": effort}
        if request.response_schema is not None:
            body["text"] = {"format": {"type": "json_schema", **_schema_format(request.response_schema)}}
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                    "strict": False,
                }
                for t in request.tools
            ]
            body["tool_choice"] = request.tool_choice
        return body

    @staticmethod
    def _response_items(m: Message) -> list[dict[str, Any]]:
        if m.role is Role.SYSTEM:
            return [{"role": "system", "content": m.content}]
        if m.role is Role.USER:
            return [{"role": "user", "content": m.content}]
        if m.role is Role.TOOL:
            output = f"ERROR: {m.content}" if m.is_error else m.content
            return [{"type": "function_call_output", "call_id": m.tool_call_id, "output": output}]
        items: list[dict[str, Any]] = []
        if m.content or not m.tool_calls:
            items.append({"role": "assistant", "content": m.content or ""})
        items.extend(
            {"type": "function_call", "call_id": c.id, "name": c.name, "arguments": json.dumps(c.arguments)}
            for c in m.tool_calls or []
        )
        return items

    def _parse_responses(self, data: dict[str, Any], request: LLMRequest, latency_ms: int) -> LLMResponse:
        if data.get("status") == "failed":
            error = data.get("error") or {}
            raise InvalidResponseError(f"OpenAI response failed: {error.get('message')}", provider=self.name)
        output = data.get("output")
        if not isinstance(output, list):
            raise InvalidResponseError("OpenAI response has no output", provider=self.name)

        texts: list[str] = []
        refusals: list[str] = []
        tool_calls: list[ToolCall] = []
        for item in output:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "function_call":
                tool_calls.append(
                    _tool_call(item.get("call_id") or item.get("id"), item.get("name"), item.get("arguments"))
                )
            elif item.get("type") == "message":
                for part in item.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "output_text":
                        texts.append(str(part.get("text") or ""))
                    elif part.get("type") == "refusal":
                        refusals.append(str(part.get("refusal") or ""))
            # "reasoning" items are not surfaced (store=false, ADR-0014)

        text = "".join(texts)
        if tool_calls:
            stop = StopReason.TOOL_USE
        elif data.get("status") == "incomplete":
            reason = (data.get("incomplete_details") or {}).get("reason") or ""
            stop = _INCOMPLETE_REASONS.get(reason, StopReason.OTHER)
        else:
            stop = StopReason.END
        if refusals and not tool_calls:
            stop, text = StopReason.REFUSAL, text or " ".join(refusals)

        usage = data.get("usage") or {}
        details = usage.get("input_tokens_details") or {}
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            stop_reason=stop,
            usage=Usage(
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cached_input_tokens=int(details.get("cached_tokens") or 0),
            ),
            provider=self.name,
            model=str(data.get("model") or request.model),
            latency_ms=latency_ms,
            structured=_structured(request, text),
        )

    # ---- Chat Completions --------------------------------------------------------------------

    def _chat_body(self, request: LLMRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [self._chat_message(m) for m in request.messages],
            # not the deprecated max_tokens, which reasoning models reject
            "max_completion_tokens": request.max_tokens or _DEFAULT_MAX_TOKENS,
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if effort := request.options.get("reasoning_effort"):
            body["reasoning_effort"] = effort
        if request.response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": _schema_format(request.response_schema),
            }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
                }
                for t in request.tools
            ]
            body["tool_choice"] = request.tool_choice
        return body

    @staticmethod
    def _chat_message(m: Message) -> dict[str, Any]:
        if m.role is Role.SYSTEM:
            return {"role": "system", "content": m.content}
        if m.role is Role.USER:
            return {"role": "user", "content": m.content}
        if m.role is Role.TOOL:
            content = f"ERROR: {m.content}" if m.is_error else m.content
            return {"role": "tool", "tool_call_id": m.tool_call_id, "content": content}
        out: dict[str, Any] = {"role": "assistant", "content": m.content or None}
        if m.tool_calls:
            out["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                }
                for c in m.tool_calls
            ]
        elif not m.content:
            out["content"] = ""
        return out

    def _parse_chat(self, data: dict[str, Any], request: LLMRequest, latency_ms: int) -> LLMResponse:
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise InvalidResponseError("OpenAI response has no choices", provider=self.name)
        choice = choices[0]
        message = choice.get("message") or {}
        text = message.get("content") or ""
        tool_calls = [
            _tool_call(
                c.get("id"), (c.get("function") or {}).get("name"), (c.get("function") or {}).get("arguments")
            )
            for c in message.get("tool_calls") or []
            if isinstance(c, dict)
        ]

        stop = _CHAT_STOP_REASONS.get(choice.get("finish_reason") or "", StopReason.OTHER)
        if message.get("refusal"):
            stop, text = StopReason.REFUSAL, text or str(message["refusal"])

        usage = data.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            stop_reason=stop,
            usage=Usage(
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                cached_input_tokens=int(details.get("cached_tokens") or 0),
            ),
            provider=self.name,
            model=str(data.get("model") or request.model),
            latency_ms=latency_ms,
            structured=_structured(request, text),
        )

    # ---- errors ------------------------------------------------------------------------------

    def _map_error(self, resp: httpx.Response) -> LLMError:
        try:
            body = resp.json()
            error = (body.get("error") if isinstance(body, dict) else None) or {}
        except ValueError:
            error = {}
        code = str(error.get("code") or error.get("type") or "")
        # The message is the provider's error text; it never contains our API key.
        msg = f"OpenAI HTTP {resp.status_code}: {error.get('message') or resp.reason_phrase}"
        status = resp.status_code
        if status in (401, 403):
            return AuthError(msg, provider=self.name)
        if status == 429:
            if code == "insufficient_quota":
                return InvalidRequestError(msg + " (billing quota exhausted)", provider=self.name)
            return RateLimitError(msg, provider=self.name, retry_after_s=_retry_after(resp))
        if status in (408, 504):
            return LLMTimeoutError(msg, provider=self.name)
        if status >= 500:
            return ProviderUnavailableError(msg, provider=self.name, retry_after_s=_retry_after(resp))
        if code == "context_length_exceeded" or status == 413:
            return ContextLengthError(msg, provider=self.name)
        return InvalidRequestError(msg, provider=self.name)


def _schema_format(schema: dict[str, Any]) -> dict[str, Any]:
    title = str(schema.get("title") or "response")
    return {"name": _SCHEMA_NAME.sub("_", title)[:64], "schema": schema, "strict": False}


def _structured(request: LLMRequest, text: str) -> dict[str, Any] | None:
    if request.response_schema is None or not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _tool_call(call_id: Any, name: Any, arguments: Any) -> ToolCall:
    cid, fname = str(call_id or ""), str(name or "")
    try:
        args = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return ToolCall(id=cid, name=fname, arguments_error="Arguments are not valid JSON")
    if not isinstance(args, dict):
        return ToolCall(id=cid, name=fname, arguments_error="Arguments must be a JSON object")
    return ToolCall(id=cid, name=fname, arguments=args)


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None
