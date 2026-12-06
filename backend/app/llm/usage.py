"""Per-run accounting of LLM calls: tokens, estimated cost, latency, failures.

In-memory for Phase 1; Phase 5 persists the same records to the `llm_calls` table.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from pydantic import BaseModel, Field

from app.llm.types import Usage


class LLMCallRecord(BaseModel):
    node: str
    provider: str
    model: str
    usage: Usage = Field(default_factory=Usage)
    cost_usd: Decimal | None = None
    latency_ms: int = 0
    attempts: int = 1
    status: str = "ok"  # ok | error
    error_type: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class UsageSummary(BaseModel):
    llm_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None  # None when any successful call had an unknown price
    cost_complete: bool


class UsageTracker:
    def __init__(self) -> None:
        self.records: list[LLMCallRecord] = []

    def record(self, record: LLMCallRecord) -> None:
        self.records.append(record)

    @property
    def total_usage(self) -> Usage:
        total = Usage()
        for r in self.records:
            total = total + r.usage
        return total

    def summary(self) -> UsageSummary:
        total = self.total_usage
        ok = [r for r in self.records if r.status == "ok"]
        known = [r.cost_usd for r in ok if r.cost_usd is not None]
        complete = len(known) == len(ok)
        return UsageSummary(
            llm_calls=len(self.records),
            input_tokens=total.input_tokens,
            output_tokens=total.output_tokens,
            cost_usd=sum(known, Decimal(0)) if complete else None,
            cost_complete=complete,
        )
