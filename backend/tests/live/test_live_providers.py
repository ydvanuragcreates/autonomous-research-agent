"""Opt-in tests against real providers: `uv run pytest -m live`.

Skipped automatically when a provider is not reachable or not configured.
"""

from __future__ import annotations

from typing import Literal

import pytest
from pydantic import BaseModel

from app.core.config import get_settings
from app.core.container import build_container
from app.llm.structured import generate_structured
from app.llm.types import Message
from app.orchestration.agent_loop import AgentStopReason, run_agent
from app.tools.executor import InvocationStatus

pytestmark = pytest.mark.live


async def _container_for(profile: str):  # type: ignore[no-untyped-def]
    container = build_container(get_settings())
    gw = container.gateway
    if not gw.is_available(profile):
        await container.aclose()
        pytest.skip(f"profile '{profile}' not configured")
    provider = gw.providers[gw.config.profiles[profile].provider]
    if not await provider.ping():
        await container.aclose()
        pytest.skip(f"provider for '{profile}' not reachable")
    return container


@pytest.mark.parametrize("profile", ["local", "hosted", "hosted-openai"])
async def test_two_tool_task(profile: str) -> None:
    container = await _container_for(profile)
    try:
        result = await run_agent(
            "Use the tools: compute (17*23)+4, and get the current time in UTC. Report both.",
            gateway=container.gateway,
            registry=container.registry,
            executor=container.executor,
            profile=profile,
        )
    finally:
        await container.aclose()
    assert result.stop_reason is AgentStopReason.COMPLETED
    used = {i.tool for i in result.tool_invocations if i.status is InvocationStatus.SUCCEEDED}
    assert used == {"builtin__calculator", "builtin__current_time"}
    assert "395" in result.answer
    assert result.usage.input_tokens > 0


class Classification(BaseModel):
    category: Literal["research", "calculation", "chit-chat"]
    needs_web_research: bool


@pytest.mark.parametrize("profile", ["local", "hosted", "hosted-openai"])
async def test_structured_output(profile: str) -> None:
    container = await _container_for(profile)
    try:
        result = await generate_structured(
            container.gateway,
            [
                Message.user(
                    "Classify this request: 'Compare pricing of the top 5 AI recruitment platforms'. "
                    "category is one of: research, calculation, chit-chat."
                )
            ],
            Classification,
            profile=profile,
        )
    finally:
        await container.aclose()
    # Plumbing check only: a schema-valid object came back (the enum is enforced by constrained
    # decoding). Whether the *answer* is right is model quality, measured by the Phase 6 benchmarks;
    # qwen2.5:3b has been observed to label this request "calculation".
    assert isinstance(result, Classification)
