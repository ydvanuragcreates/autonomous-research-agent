"""Run limits and the checks that enforce them.

Every limit is enforced in code. When one trips, the run does not fail: it stops researching and
produces a report marked partial, with the reason stated.
"""

from __future__ import annotations

import time

from pydantic import BaseModel, Field

from app.orchestration.state import ResearchState, UsageDelta


class RunLimits(BaseModel):
    max_rounds: int = Field(default=3, ge=1, le=10, description="Research rounds incl. the first")
    max_total_tasks: int = Field(default=16, ge=1, le=100)
    max_tasks_per_plan: int = Field(default=6, ge=1, le=20)
    max_parallel_tasks: int = Field(default=3, ge=1, le=16)
    max_steps_per_task: int = Field(default=6, ge=1, le=30)
    max_entities: int = Field(default=6, ge=1, le=20)
    max_tool_calls: int = Field(default=40, ge=1, le=1000)
    max_tokens: int = Field(default=400_000, ge=1000)
    max_cost_usd: float | None = Field(default=2.0, ge=0)
    max_wall_time_s: float = Field(default=1200, gt=0)
    allow_clarification: bool = False
    recursion_limit: int = Field(default=100, ge=10)


def budget_exceeded(state: ResearchState, limits: RunLimits, extra: UsageDelta | None = None) -> str | None:
    """Return a human-readable reason if any run budget is exhausted, else None."""
    usage = state.get("usage") or UsageDelta()
    if extra is not None:
        usage = usage + extra
    if usage.tool_calls >= limits.max_tool_calls:
        return f"tool-call budget reached ({limits.max_tool_calls})"
    if usage.input_tokens + usage.output_tokens >= limits.max_tokens:
        return f"token budget reached ({limits.max_tokens})"
    if limits.max_cost_usd is not None and usage.cost_usd >= limits.max_cost_usd:
        return f"cost budget reached (${limits.max_cost_usd:.2f})"
    started = state.get("started_at")
    if started is not None and time.time() - started >= limits.max_wall_time_s:
        return f"time budget reached ({limits.max_wall_time_s:.0f}s)"
    return None
