"""Exercises the real Anthropic SDK request/response path against a mock HTTP transport."""

from __future__ import annotations

import json
from typing import Any

import httpx2 as httpx  # the Anthropic SDK uses httpx2, which keeps the httpx API
import pytest

from app.llm.errors import AuthError, ContextLengthError, ProviderUnavailableError, RateLimitError
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.types import LLMRequest, Message, StopReason, ToolCall, ToolSpec


def message_body(content: list[dict[str, Any]], stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-test",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 40},
    }


def provider_with(handler: Any) -> tuple[AnthropicProvider, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return handler(request)  # type: ignore[no-any-return]

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    return AnthropicProvider("test-key", base_url="http://anthropic.test", http_client=client), seen


TOOL = ToolSpec(
    name="builtin__calculator", description="calc", parameters={"type": "object", "properties": {}}
)


async def test_message_conversion_and_tool_use_parsing() -> None:
    body = message_body(
        [
            {"type": "text", "text": "Let me compute."},
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "builtin__calculator",
                "input": {"expression": "2*3"},
            },
        ],
        stop_reason="tool_use",
    )
    provider, seen = provider_with(lambda r: httpx.Response(200, json=body))
    c1 = ToolCall(id="toolu_a", name="builtin__calculator", arguments={"expression": "1"})
    c2 = ToolCall(id="toolu_b", name="builtin__calculator", arguments={"expression": "2"})
    history = [
        Message.system("sys"),
        Message.user("q"),
        Message.assistant("", [c1, c2]),
        Message.tool(c1, "1 = 1"),
        Message.tool(c2, "bad", is_error=True),
    ]
    resp = await provider.complete(
        LLMRequest(model="claude-test", messages=history, tools=[TOOL], temperature=0.3, max_tokens=256)
    )

    sent = seen[0]
    assert sent["system"] == "sys"
    assert "temperature" not in sent
    assert sent["max_tokens"] == 256
    assert sent["tool_choice"] == {"type": "auto"}
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
    results = sent["messages"][2]["content"]  # both tool results merged into one user message
    assert [b["tool_use_id"] for b in results] == ["toolu_a", "toolu_b"]
    assert results[1]["is_error"] is True

    assert resp.text == "Let me compute."
    assert resp.tool_calls == [
        ToolCall(id="toolu_1", name="builtin__calculator", arguments={"expression": "2*3"})
    ]
    assert resp.stop_reason is StopReason.TOOL_USE
    # Anthropic reports the 40 cache reads beside the 100 uncached input tokens: 140 prompt tokens.
    assert (resp.usage.input_tokens, resp.usage.output_tokens, resp.usage.cached_input_tokens) == (
        140,
        20,
        40,
    )


async def test_structured_output_uses_output_config() -> None:
    provider, seen = provider_with(
        lambda r: httpx.Response(200, json=message_body([{"type": "text", "text": '{"a": 1}'}]))
    )
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False}
    resp = await provider.complete(
        LLMRequest(
            model="claude-test",
            messages=[Message.user("x")],
            response_schema=schema,
            options={"effort": "low"},
        )
    )
    assert seen[0]["output_config"] == {"format": {"type": "json_schema", "schema": schema}, "effort": "low"}
    assert resp.structured == {"a": 1}


def test_hosted_schema_strips_unsupported_constraints() -> None:
    from app.llm.providers.anthropic import hosted_schema
    from app.llm.structured import strict_json_schema
    from app.orchestration.state import EvaluationVerdict, PlanOutput, TaskSpec

    raw = {
        "type": "object",
        "properties": {
            "xs": {
                "type": "array",
                "minItems": 3,
                "maxItems": 5,
                "items": {"type": "string", "maxLength": 9},
            },
            "n": {"type": "integer", "minimum": 0, "maximum": 3},
        },
    }
    assert hosted_schema(raw) == {
        "type": "object",
        "properties": {
            "xs": {"type": "array", "minItems": 1, "items": {"type": "string"}},
            "n": {"type": "integer"},
        },
    }
    for model in (TaskSpec, PlanOutput, EvaluationVerdict):
        dumped = json.dumps(hosted_schema(strict_json_schema(model)))
        assert "maxLength" not in dumped and "maxItems" not in dumped


def error(status: int, etype: str, message: str, headers: dict[str, str] | None = None) -> Any:
    return lambda r: httpx.Response(
        status, json={"type": "error", "error": {"type": etype, "message": message}}, headers=headers
    )


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (error(401, "authentication_error", "bad key"), AuthError),
        (error(529, "overloaded_error", "overloaded"), ProviderUnavailableError),
        (error(400, "invalid_request_error", "prompt is too long: 300000 tokens"), ContextLengthError),
    ],
)
async def test_error_mapping(handler: Any, expected: type[Exception]) -> None:
    provider, _ = provider_with(handler)
    with pytest.raises(expected):
        await provider.complete(LLMRequest(model="claude-test", messages=[Message.user("x")]))


async def test_rate_limit_carries_retry_after() -> None:
    provider, _ = provider_with(error(429, "rate_limit_error", "slow down", {"retry-after": "7"}))
    with pytest.raises(RateLimitError) as info:
        await provider.complete(LLMRequest(model="claude-test", messages=[Message.user("x")]))
    assert info.value.retry_after_s == 7.0
