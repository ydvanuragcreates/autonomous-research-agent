"""The OpenAI adapter against a mock HTTP transport: wire format in both directions and error mapping."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import BACKEND_ROOT, Settings
from app.llm.config import load_models_config
from app.llm.errors import (
    AuthError,
    ContextLengthError,
    InvalidRequestError,
    InvalidResponseError,
    LLMTimeoutError,
    ProviderUnavailableError,
    RateLimitError,
)
from app.llm.factory import build_providers
from app.llm.providers.openai import OpenAIProvider
from app.llm.types import LLMRequest, Message, StopReason, ToolCall, ToolSpec, Usage

TOOL = ToolSpec(
    name="research__web_search", description="search", parameters={"type": "object", "properties": {}}
)


def completion(message: dict[str, Any], finish: str = "stop", **usage: Any) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "gpt-test-2026",
        "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 100},
            **usage,
        },
    }


def provider_with(handler: Any) -> tuple[OpenAIProvider, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)  # type: ignore[no-any-return]

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    return OpenAIProvider("sk-test", base_url="http://openai.test/v1/", http_client=client), seen


def response(output: list[dict[str, Any]], status: str = "completed", **extra: Any) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "model": "gpt-test-2026",
        "status": status,
        "output": output,
        "usage": {"input_tokens": 120, "output_tokens": 30, "input_tokens_details": {"cached_tokens": 100}},
        **extra,
    }


def official_with(handler: Any) -> tuple[OpenAIProvider, list[httpx.Request]]:
    """A provider on the default (official) base URL, which uses the Responses API."""
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)  # type: ignore[no-any-return]

    return OpenAIProvider(
        "sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    ), seen


def message_item(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


async def test_responses_wire_format_and_tool_call_parsing() -> None:
    body = response(
        [
            {"type": "reasoning", "id": "rs_1", "summary": []},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "research__web_search",
                "arguments": '{"query": "x"}',
            },
            {
                "type": "function_call",
                "call_id": "call_2",
                "name": "research__web_search",
                "arguments": "[1]",
            },
        ]
    )
    provider, seen = official_with(lambda r: httpx.Response(200, json=body))
    c1 = ToolCall(id="call_a", name="research__web_search", arguments={"query": "a"})
    history = [
        Message.system("sys"),
        Message.user("q"),
        Message.assistant("thinking aloud", [c1]),
        Message.tool(c1, "boom", is_error=True),
    ]
    resp = await provider.complete(
        LLMRequest(
            model="gpt-test",
            messages=history,
            tools=[TOOL],
            max_tokens=256,
            options={"reasoning_effort": "low"},
        )
    )

    request = seen[0]
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == "Bearer sk-test"
    sent = json.loads(request.content)
    assert sent["max_output_tokens"] == 256 and sent["store"] is False
    assert sent["reasoning"] == {"effort": "low"} and "temperature" not in sent
    assert sent["tool_choice"] == "auto"
    assert sent["tools"][0] == {
        "type": "function",
        "name": "research__web_search",
        "description": "search",
        "parameters": {"type": "object", "properties": {}},
        "strict": False,
    }
    assert sent["input"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "thinking aloud"},
        {
            "type": "function_call",
            "call_id": "call_a",
            "name": "research__web_search",
            "arguments": '{"query": "a"}',
        },
        {"type": "function_call_output", "call_id": "call_a", "output": "ERROR: boom"},
    ]

    assert resp.stop_reason is StopReason.TOOL_USE and resp.model == "gpt-test-2026" and resp.text == ""
    assert resp.tool_calls[0] == ToolCall(id="call_1", name="research__web_search", arguments={"query": "x"})
    assert resp.tool_calls[1].arguments_error == "Arguments must be a JSON object"
    assert resp.usage == Usage(input_tokens=120, output_tokens=30, cached_input_tokens=100)


async def test_responses_structured_output_and_stop_reasons() -> None:
    schema = {"title": "Task Spec!", "type": "object", "properties": {"goal": {"type": "string"}}}
    provider, seen = official_with(
        lambda r: httpx.Response(200, json=response([message_item('{"goal": "g"}')]))
    )
    resp = await provider.complete(
        LLMRequest(model="m", messages=[Message.user("q")], response_schema=schema, temperature=0.2)
    )
    sent = json.loads(seen[0].content)
    assert sent["temperature"] == 0.2 and "tools" not in sent and "reasoning" not in sent
    assert sent["text"] == {
        "format": {"type": "json_schema", "name": "Task_Spec_", "schema": schema, "strict": False}
    }
    assert (
        resp.structured == {"goal": "g"}
        and resp.stop_reason is StopReason.END
        and resp.text == '{"goal": "g"}'
    )

    cases = [
        (
            response([message_item("cut")], "incomplete", incomplete_details={"reason": "max_output_tokens"}),
            StopReason.MAX_TOKENS,
        ),
        (response([], "incomplete", incomplete_details={"reason": "content_filter"}), StopReason.REFUSAL),
        (
            response(
                [{"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "no"}]}]
            ),
            StopReason.REFUSAL,
        ),
    ]
    for body, expected in cases:
        provider, _ = official_with(lambda r, b=body: httpx.Response(200, json=b))
        assert (
            await provider.complete(LLMRequest(model="m", messages=[Message.user("q")]))
        ).stop_reason is expected

    for bad in (response([], "failed", error={"message": "server_error"}), {"object": "response"}):
        provider, _ = official_with(lambda r, b=bad: httpx.Response(200, json=b))
        with pytest.raises(InvalidResponseError):
            await provider.complete(LLMRequest(model="m", messages=[Message.user("q")]))


async def test_api_selection() -> None:
    chat_body = completion({"content": "ok"})
    # official endpoint -> Responses; a profile can force Chat Completions
    provider, seen = official_with(lambda r: httpx.Response(200, json=chat_body))
    await provider.complete(
        LLMRequest(model="m", messages=[Message.user("q")], options={"openai_api": "chat"})
    )
    assert seen[0].url.path == "/v1/chat/completions"
    # a compatible server (custom base URL) -> Chat Completions; a profile can force Responses
    provider, seen = provider_with(lambda r: httpx.Response(200, json=response([message_item("ok")])))
    await provider.complete(
        LLMRequest(model="m", messages=[Message.user("q")], options={"openai_api": "responses"})
    )
    assert seen[0].url.path == "/v1/responses"
    with pytest.raises(InvalidRequestError, match="openai_api"):
        await provider.complete(
            LLMRequest(model="m", messages=[Message.user("q")], options={"openai_api": "x"})
        )


async def test_request_wire_format_and_tool_call_parsing() -> None:
    body = completion(
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "research__web_search", "arguments": '{"query": "x"}'},
                },
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "research__web_search", "arguments": "[1, 2]"},
                },
                {
                    "id": "call_3",
                    "type": "function",
                    "function": {"name": "research__web_search", "arguments": "{not json"},
                },
            ],
        },
        finish="tool_calls",
    )
    provider, seen = provider_with(lambda r: httpx.Response(200, json=body))
    c1 = ToolCall(id="call_a", name="research__web_search", arguments={"query": "a"})
    history = [
        Message.system("sys"),
        Message.user("q"),
        Message.assistant("", [c1]),
        Message.tool(c1, "boom", is_error=True),
    ]
    resp = await provider.complete(
        LLMRequest(
            model="gpt-test",
            messages=history,
            tools=[TOOL],
            max_tokens=256,
            options={"reasoning_effort": "low"},
        )
    )

    request = seen[0]
    assert str(request.url) == "http://openai.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    sent = json.loads(request.content)
    assert sent["max_completion_tokens"] == 256 and "max_tokens" not in sent
    assert "temperature" not in sent  # only sent when the profile sets it
    assert sent["reasoning_effort"] == "low"
    assert sent["tool_choice"] == "auto"
    assert sent["tools"][0] == {
        "type": "function",
        "function": {
            "name": "research__web_search",
            "description": "search",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    assert [m["role"] for m in sent["messages"]] == ["system", "user", "assistant", "tool"]
    assert sent["messages"][2]["tool_calls"][0]["function"] == {
        "name": "research__web_search",
        "arguments": '{"query": "a"}',
    }
    assert sent["messages"][3] == {"role": "tool", "tool_call_id": "call_a", "content": "ERROR: boom"}

    assert (
        resp.stop_reason is StopReason.TOOL_USE
        and resp.provider == "openai"
        and resp.model == "gpt-test-2026"
    )
    assert resp.tool_calls[0].arguments == {"query": "x"} and resp.tool_calls[0].arguments_error is None
    assert resp.tool_calls[1].arguments_error == "Arguments must be a JSON object"
    assert resp.tool_calls[2].arguments_error == "Arguments are not valid JSON"
    # prompt_tokens includes the cached part, as cost accounting expects
    assert resp.usage == Usage(input_tokens=120, output_tokens=30, cached_input_tokens=100)


async def test_structured_output_and_temperature() -> None:
    schema = {"title": "Task Spec!", "type": "object", "properties": {"goal": {"type": "string"}}}
    provider, seen = provider_with(
        lambda r: httpx.Response(200, json=completion({"content": '{"goal": "g"}'}))
    )
    resp = await provider.complete(
        LLMRequest(model="m", messages=[Message.user("q")], response_schema=schema, temperature=0.2)
    )
    sent = json.loads(seen[0].content)
    assert sent["temperature"] == 0.2
    assert sent["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "Task_Spec_", "schema": schema, "strict": False},
    }
    assert "tools" not in sent
    assert resp.structured == {"goal": "g"} and resp.stop_reason is StopReason.END


async def test_refusal_and_length() -> None:
    provider, _ = provider_with(
        lambda r: httpx.Response(200, json=completion({"content": None, "refusal": "I can't help"}))
    )
    resp = await provider.complete(LLMRequest(model="m", messages=[Message.user("q")]))
    assert resp.stop_reason is StopReason.REFUSAL and resp.text == "I can't help"
    provider, _ = provider_with(
        lambda r: httpx.Response(200, json=completion({"content": "cut"}, finish="length"))
    )
    assert (
        await provider.complete(LLMRequest(model="m", messages=[Message.user("q")]))
    ).stop_reason is StopReason.MAX_TOKENS


def error(status: int, code: str = "", headers: dict[str, str] | None = None) -> Any:
    body = {"error": {"message": "nope", "type": "invalid_request_error", "code": code or None}}
    return lambda r: httpx.Response(status, json=body, headers=headers or {})


@pytest.mark.parametrize(
    ("handler", "expected", "retryable"),
    [
        (error(401), AuthError, False),
        (error(403), AuthError, False),
        (error(429, headers={"retry-after": "7"}), RateLimitError, True),
        (error(429, "insufficient_quota"), InvalidRequestError, False),
        (error(400, "context_length_exceeded"), ContextLengthError, False),
        (error(400), InvalidRequestError, False),
        (error(503), ProviderUnavailableError, True),
        (error(504), LLMTimeoutError, True),
        (lambda r: httpx.Response(200, text="<html>"), InvalidResponseError, False),
        (lambda r: httpx.Response(200, json={"choices": []}), InvalidResponseError, False),
    ],
)
async def test_error_mapping(handler: Any, expected: type[Exception], retryable: bool) -> None:
    provider, _ = provider_with(handler)
    with pytest.raises(expected) as info:
        await provider.complete(LLMRequest(model="m", messages=[Message.user("q")]))
    assert info.value.retryable is retryable  # type: ignore[attr-defined]
    assert "sk-test" not in str(info.value)
    if expected is RateLimitError:
        assert info.value.retry_after_s == 7.0  # type: ignore[attr-defined]


async def test_transport_failures() -> None:
    def timeout(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=r)

    def refused(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=r)

    for handler, expected in ((timeout, LLMTimeoutError), (refused, ProviderUnavailableError)):
        provider, _ = provider_with(handler)
        with pytest.raises(expected):
            await provider.complete(LLMRequest(model="m", messages=[Message.user("q")]))


def test_factory_and_pricing(tmp_path: Path) -> None:
    config = load_models_config(BACKEND_ROOT / "config" / "models.yaml")
    assert config.profiles["hosted-openai"].provider == "openai"
    without = build_providers(Settings(openai_api_key=None, anthropic_api_key=None), config)
    assert "openai" not in without and "ollama" in without
    with_key = build_providers(Settings(openai_api_key="sk-x", anthropic_api_key=None), config)  # type: ignore[arg-type]
    assert isinstance(with_key["openai"], OpenAIProvider)
    # 120 prompt tokens of which 100 cached, 30 output, at $2 / $0.10 / $10 per million
    cost = config.cost_usd(
        "openai", "gpt-6.2-sol", Usage(input_tokens=120, output_tokens=30, cached_input_tokens=100)
    )
    assert cost == (Decimal(20) * 2 + Decimal(100) * Decimal("0.10") + Decimal(30) * 10) / Decimal(1_000_000)
