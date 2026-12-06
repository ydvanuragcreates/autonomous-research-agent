"""Deterministic test doubles."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.llm.config import ModelsConfig
from app.llm.gateway import LLMGateway, RetryPolicy
from app.llm.types import LLMRequest, LLMResponse, StopReason, ToolCall, Usage


def text(
    content: str, *, stop: StopReason = StopReason.END, structured: dict[str, Any] | None = None
) -> LLMResponse:
    return LLMResponse(
        text=content,
        stop_reason=stop,
        usage=Usage(input_tokens=10, output_tokens=5),
        provider="scripted",
        model="scripted-model",
        structured=structured,
    )


def calls(*tool_calls: tuple[str, dict[str, Any]]) -> LLMResponse:
    return LLMResponse(
        tool_calls=[ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(tool_calls)],
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=10, output_tokens=5),
        provider="scripted",
        model="scripted-model",
    )


class ScriptedProvider:
    """Returns (or raises) queued items in order and records every request."""

    name = "scripted"

    def __init__(self, script: Sequence[LLMResponse | Exception]) -> None:
        self.script = list(script)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self.script:
            raise AssertionError("ScriptedProvider ran out of responses")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


def models_config(**overrides: Any) -> ModelsConfig:
    raw: dict[str, Any] = {
        "default_profile": "test",
        "profiles": {
            "test": {"provider": "scripted", "model": "scripted-model"},
            "notools": {
                "provider": "scripted",
                "model": "plain",
                "capabilities": {"tools": False, "json_schema": False},
            },
            "missing": {"provider": "nowhere", "model": "x"},
        },
        "pricing": {"scripted/scripted-model": {"input": 3, "output": 15}},
    }
    raw.update(overrides)
    return ModelsConfig.model_validate(raw)


def gateway_with(provider: ScriptedProvider, **config_overrides: Any) -> LLMGateway:
    return LLMGateway(
        models_config(**config_overrides),
        {"scripted": provider},
        retry=RetryPolicy(max_attempts=3, base_delay_s=0),
    )
