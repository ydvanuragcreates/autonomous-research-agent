from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.llm.errors import CapabilityError, InvalidRequestError, LLMTimeoutError, ProviderUnavailableError
from app.llm.providers.ollama import OllamaProvider
from app.llm.types import LLMRequest, Message, StopReason, ToolCall, ToolSpec


def provider_returning(handler: Any) -> tuple[OllamaProvider, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return handler(request)  # type: ignore[no-any-return]

    client = httpx.AsyncClient(base_url="http://ollama", transport=httpx.MockTransport(wrapped))
    return OllamaProvider("http://ollama", client=client), seen


TOOL = ToolSpec(
    name="builtin__calculator", description="calc", parameters={"type": "object", "properties": {}}
)


async def test_builds_payload_and_parses_tool_calls() -> None:
    body = {
        "model": "qwen2.5:3b",
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"function": {"name": "builtin__calculator", "arguments": {"expression": "1+1"}}},
                {"function": {"name": "builtin__calculator", "arguments": '{"expression": "2+2"}'}},
                {"function": {"name": "builtin__calculator", "arguments": "not json"}},
            ],
        },
        "done_reason": "stop",
        "prompt_eval_count": 120,
        "eval_count": 30,
    }
    provider, seen = provider_returning(lambda r: httpx.Response(200, json=body))
    history = [
        Message.system("sys"),
        Message.user("q"),
        Message.assistant("", [ToolCall(id="a", name="builtin__calculator", arguments={"expression": "3"})]),
        Message.tool(ToolCall(id="a", name="builtin__calculator"), "3 = 3"),
    ]
    resp = await provider.complete(
        LLMRequest(
            model="qwen2.5:3b",
            messages=history,
            tools=[TOOL],
            temperature=0.1,
            max_tokens=50,
            options={"num_ctx": 8192, "effort": "ignored"},
        )
    )

    payload = seen[0]
    assert payload["stream"] is False
    assert payload["options"] == {"num_ctx": 8192, "temperature": 0.1, "num_predict": 50}
    assert payload["tools"][0]["function"]["name"] == "builtin__calculator"
    assert payload["messages"][2]["tool_calls"][0]["function"]["arguments"] == {"expression": "3"}
    assert payload["messages"][3] == {"role": "tool", "content": "3 = 3", "tool_name": "builtin__calculator"}

    assert resp.stop_reason is StopReason.TOOL_USE
    assert [c.arguments for c in resp.tool_calls[:2]] == [{"expression": "1+1"}, {"expression": "2+2"}]
    assert resp.tool_calls[2].arguments_error is not None
    assert len({c.id for c in resp.tool_calls}) == 3  # ids generated and unique
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (120, 30)


async def test_structured_output_and_tool_choice_none() -> None:
    body = {"model": "m", "message": {"role": "assistant", "content": '{"a": 1}'}, "done_reason": "stop"}
    provider, seen = provider_returning(lambda r: httpx.Response(200, json=body))
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
    resp = await provider.complete(
        LLMRequest(
            model="m", messages=[Message.user("x")], tools=[TOOL], tool_choice="none", response_schema=schema
        )
    )
    assert "tools" not in seen[0]
    assert seen[0]["format"] == schema
    assert resp.structured == {"a": 1}
    assert resp.stop_reason is StopReason.END


async def test_length_stop_reason() -> None:
    body = {"model": "m", "message": {"role": "assistant", "content": "partial"}, "done_reason": "length"}
    provider, _ = provider_returning(lambda r: httpx.Response(200, json=body))
    resp = await provider.complete(LLMRequest(model="m", messages=[Message.user("x")]))
    assert resp.stop_reason is StopReason.MAX_TOKENS


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (404, "model 'x' not found", InvalidRequestError),
        (400, "registry.ollama.ai/library/x does not support tools", CapabilityError),
        (500, "boom", ProviderUnavailableError),
    ],
)
async def test_error_mapping(status: int, error: str, expected: type[Exception]) -> None:
    provider, _ = provider_returning(lambda r: httpx.Response(status, json={"error": error}))
    with pytest.raises(expected):
        await provider.complete(LLMRequest(model="x", messages=[Message.user("x")]))


async def test_transport_errors() -> None:
    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    for handler, expected in ((refuse, ProviderUnavailableError), (slow, LLMTimeoutError)):
        provider, _ = provider_returning(handler)
        with pytest.raises(expected):
            await provider.complete(LLMRequest(model="x", messages=[Message.user("x")]))
