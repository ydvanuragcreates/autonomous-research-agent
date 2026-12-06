"""Per-run operational metrics (architecture §12): tokens, cost, duration, tool success and duplicate
rates, quote-verification rate and coverage. Computed from what the run store keeps, so they are the
same for live runs and for benchmark runs."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from app.execution.records import RunPhase, RunRecord
from app.orchestration.state import ReportMetrics, UsageDelta

EXECUTED = ("succeeded", "failed", "timeout")


class RunStats(BaseModel):
    """Raw inputs, as the store returns them."""

    record: RunRecord
    usage: UsageDelta | None = None
    report: ReportMetrics | None = None
    tool_statuses: dict[str, int] = Field(default_factory=dict)


class RunMetrics(BaseModel):
    run_id: str
    session_id: str | None
    phase: RunPhase
    profile: str | None
    created_at: datetime
    duration_s: float | None
    llm_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cost_complete: bool  # False: some model had no configured price, so cost_usd is a lower bound
    tool_calls: int  # executed (not cached, not refused)
    tool_success_rate: float | None
    duplicate_rate: float | None  # calls answered from the run's cache / all calls that reached a tool
    refused_tool_calls: int  # refused by policy, allowlist or budget
    verification_rate: float | None
    coverage_ratio: float | None


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 3) if denominator else None


def run_metrics(stats: RunStats) -> RunMetrics:
    r, usage, statuses = stats.record, stats.usage or UsageDelta(), stats.tool_statuses
    executed = sum(statuses.get(s, 0) for s in EXECUTED)
    cached = statuses.get("cached", 0)
    duration = (r.finished_at - r.created_at).total_seconds() if r.finished_at else None
    return RunMetrics(
        run_id=r.id,
        session_id=r.session_id,
        phase=r.phase,
        profile=r.profile,
        created_at=r.created_at,
        duration_s=round(duration, 1) if duration is not None else None,
        llm_calls=usage.llm_calls,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=round(usage.cost_usd, 6),
        cost_complete=usage.cost_complete,
        tool_calls=executed,
        tool_success_rate=_rate(statuses.get("succeeded", 0), executed),
        duplicate_rate=_rate(cached, executed + cached),
        refused_tool_calls=statuses.get("rejected", 0),
        verification_rate=stats.report.verification_rate if stats.report else None,
        coverage_ratio=stats.report.coverage_ratio if stats.report else None,
    )


class MetricsSummary(BaseModel):
    runs: int
    by_phase: dict[str, int]
    llm_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cost_complete: bool
    tool_calls: int
    tool_success_rate: float | None
    duplicate_rate: float | None
    mean_verification_rate: float | None
    mean_coverage_ratio: float | None


def _mean(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return round(sum(present) / len(present), 3) if present else None


def summarise(rows: list[RunMetrics], stats: list[RunStats]) -> MetricsSummary:
    totals: dict[str, int] = {}
    for s in stats:
        for status, n in s.tool_statuses.items():
            totals[status] = totals.get(status, 0) + n
    executed = sum(totals.get(s, 0) for s in EXECUTED)
    by_phase: dict[str, int] = {}
    for m in rows:
        by_phase[m.phase.value] = by_phase.get(m.phase.value, 0) + 1
    return MetricsSummary(
        runs=len(rows),
        by_phase=by_phase,
        llm_calls=sum(m.llm_calls for m in rows),
        input_tokens=sum(m.input_tokens for m in rows),
        output_tokens=sum(m.output_tokens for m in rows),
        cost_usd=round(sum(m.cost_usd for m in rows), 6),
        cost_complete=all(m.cost_complete for m in rows),
        tool_calls=executed,
        tool_success_rate=_rate(totals.get("succeeded", 0), executed),
        duplicate_rate=_rate(totals.get("cached", 0), executed + totals.get("cached", 0)),
        mean_verification_rate=_mean([m.verification_rate for m in rows]),
        mean_coverage_ratio=_mean([m.coverage_ratio for m in rows]),
    )
