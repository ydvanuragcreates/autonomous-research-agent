"""Helpers shared by graph nodes."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from app.llm.structured import generate_structured
from app.llm.types import Message
from app.llm.usage import UsageTracker
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.state import ResearchState, UsageDelta


def limits_of(state: ResearchState) -> RunLimits:
    limits = state.get("limits")
    if isinstance(limits, RunLimits):
        return limits
    if isinstance(limits, dict):
        return RunLimits.model_validate(limits)
    return RunLimits()


def usage_delta(tracker: UsageTracker, tool_calls: int = 0) -> UsageDelta:
    summary = tracker.summary()
    return UsageDelta(
        llm_calls=summary.llm_calls,
        input_tokens=summary.input_tokens,
        output_tokens=summary.output_tokens,
        cost_usd=float(summary.cost_usd or 0),
        cost_complete=summary.cost_complete,
        tool_calls=tool_calls,
    )


async def structured_call[T: BaseModel](
    deps: GraphDeps,
    state: ResearchState,
    messages: list[Message],
    schema: type[T],
    *,
    role: str,
    node: str,
    usage: UsageTracker,
) -> T:
    return await generate_structured(
        deps.gateway,
        messages,
        schema,
        profile=state.get("profile"),
        role=role,
        usage=usage,
        node=node,
    )


def emit(deps: GraphDeps, state: ResearchState, event_type: str, **data: Any) -> None:
    deps.emit(state.get("run_id", ""), event_type, data)


def bullet(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "- (none)"


def clip(text: str, limit: int, *, truncated: bool = False) -> str:
    """Shorten to `limit` characters at a word boundary, marking the cut with an ellipsis.

    `truncated=True` marks text that was already cut elsewhere (e.g. by a decoder length bound) and
    drops its possibly partial last word."""
    text = " ".join(text.split())
    if len(text) <= limit and not truncated:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0] or text[: limit - 1]
    return cut.rstrip(" ,;:.") + "…"
