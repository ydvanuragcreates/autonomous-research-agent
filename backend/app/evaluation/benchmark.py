"""Benchmark definitions, scoring and runner.

A benchmark is an objective plus must-find facts with accepted values. Scoring reads what the report
*shows*: the value in the comparison-table cell (the best-sourced verified value). A fact is

- correct:  the shown value matches an accepted value;
- conflict: the cell shows disagreeing values and one of them is accepted (the reader is warned);
- wrong:    a value is shown and none is accepted (the failure that matters most);
- missing:  nothing verified was found (the report says "Not found").

Accepted values are matched by tokens: every token of an accepted alternative must occur in the shown
value, so "apache" accepts "Apache License 2.0" and "bsd" accepts "BSD-3-Clause".
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from app.execution.run_executor import RunExecutor, RunPhase
from app.orchestration.budgets import RunLimits
from app.orchestration.state import CellStatus, Coverage, Finding, Report, UsageDelta
from app.research.verification import normalise, tokens


class ExpectedFact(BaseModel):
    subject: str
    attribute: list[str] = Field(description="Keywords; a coverage attribute containing any of them matches")
    accepted: list[str] = Field(min_length=1)


class Benchmark(BaseModel):
    id: str
    objective: str
    expected_entities: list[str] = Field(default_factory=list)
    facts: list[ExpectedFact] = Field(default_factory=list)
    options: dict[str, Any] = Field(default_factory=dict)  # RunLimits overrides


class FactStatus(StrEnum):
    CORRECT = "correct"
    CONFLICT = "conflict"
    WRONG = "wrong"
    MISSING = "missing"


class FactResult(BaseModel):
    subject: str
    attribute: str
    accepted: list[str]
    shown: list[str] = Field(default_factory=list)
    status: FactStatus


class BenchmarkResult(BaseModel):
    id: str
    profile: str | None
    phase: str
    error: str | None = None
    duration_s: float
    usage: UsageDelta = Field(default_factory=UsageDelta)
    entities_recognised: float | None = None
    findings: int = 0
    verified_findings: int = 0
    verification_rate: float | None = None
    citations: int = 0
    uncited_paragraphs: int = 0
    coverage_ratio: float | None = None
    tool_success_rate: float | None = None  # succeeded / executed tool calls
    duplicate_rate: float | None = None  # calls answered from the run cache / calls that reached a tool
    facts: list[FactResult] = Field(default_factory=list)

    def count(self, status: FactStatus) -> int:
        return sum(1 for f in self.facts if f.status is status)

    @property
    def fact_accuracy(self) -> float | None:
        return round(self.count(FactStatus.CORRECT) / len(self.facts), 3) if self.facts else None


def load_benchmarks(paths: Iterable[Path]) -> list[Benchmark]:
    return [Benchmark.model_validate(yaml.safe_load(p.read_text(encoding="utf-8"))) for p in paths]


def accepts(accepted: list[str], value: str) -> bool:
    have = set(tokens(value))
    return any(set(tokens(alt)) <= have for alt in accepted if tokens(alt))


def _matches_attribute(attribute: str, keywords: list[str]) -> bool:
    name = normalise(attribute)
    return any(normalise(k) in name for k in keywords)


def shown_values(
    fact: ExpectedFact, coverage: Coverage | None, findings: list[Finding]
) -> tuple[list[str], bool]:
    """Values the report shows for this fact, and whether the cell is a conflict."""
    subject = normalise(fact.subject)
    if coverage is not None:
        for cell in coverage.cells:
            if normalise(cell.subject) == subject and _matches_attribute(cell.attribute, fact.attribute):
                if cell.values:
                    return list(cell.values), cell.status is CellStatus.CONFLICT
    # No matching cell (e.g. the spec named the attribute differently): fall back to verified findings.
    matching = sorted(
        (
            f
            for f in findings
            if f.verified
            and normalise(f.subject) == subject
            and _matches_attribute(f.attribute, fact.attribute)
        ),
        key=lambda f: -f.source_score,
    )
    values = list(dict.fromkeys(f.value for f in matching))
    return values, False


def score_facts(benchmark: Benchmark, coverage: Coverage | None, findings: list[Finding]) -> list[FactResult]:
    results = []
    for fact in benchmark.facts:
        shown, conflict = shown_values(fact, coverage, findings)
        if not shown:
            status = FactStatus.MISSING
        elif conflict:
            status = (
                FactStatus.CONFLICT if any(accepts(fact.accepted, v) for v in shown) else FactStatus.WRONG
            )
        else:
            status = FactStatus.CORRECT if accepts(fact.accepted, shown[0]) else FactStatus.WRONG
        results.append(
            FactResult(
                subject=fact.subject,
                attribute="/".join(fact.attribute),
                accepted=fact.accepted,
                shown=shown,
                status=status,
            )
        )
    return results


def score_run(
    benchmark: Benchmark,
    state: dict[str, Any],
    *,
    profile: str | None,
    phase: str,
    error: str | None,
    duration_s: float,
) -> BenchmarkResult:
    findings: list[Finding] = list(state.get("findings", {}).values())
    evaluation = state.get("evaluation")
    coverage = evaluation.coverage if evaluation is not None else None
    report: Report | None = state.get("report")
    spec = state.get("task_spec")
    known = {normalise(e) for e in [*(spec.entities if spec else []), *state.get("entities", [])]}
    expected = [normalise(e) for e in benchmark.expected_entities]
    metrics = report.metrics if report else None
    return BenchmarkResult(
        id=benchmark.id,
        profile=profile,
        phase=phase,
        error=error,
        duration_s=round(duration_s, 1),
        usage=state.get("usage") or UsageDelta(),
        entities_recognised=round(sum(e in known for e in expected) / len(expected), 3) if expected else None,
        findings=len(findings),
        verified_findings=sum(f.verified for f in findings),
        verification_rate=metrics.verification_rate if metrics else None,
        citations=metrics.citations if metrics else 0,
        uncited_paragraphs=metrics.uncited_paragraphs if metrics else 0,
        coverage_ratio=metrics.coverage_ratio if metrics else None,
        facts=score_facts(benchmark, coverage, findings),
    )


async def run_benchmark(
    runs: RunExecutor, benchmark: Benchmark, *, profile: str | None, timeout_s: float = 1800
) -> tuple[BenchmarkResult, str | None]:
    limits = RunLimits().model_copy(update=benchmark.options)
    started = time.monotonic()
    record = await runs.start(benchmark.objective, limits=limits, profile=profile)
    try:
        record = await runs.wait(record.id, timeout=timeout_s)
    except TimeoutError:
        record = await runs.cancel(record.id)
    state = await runs.state(record.id)
    phase = record.phase.value if record.phase is not RunPhase.AWAITING_INPUT else "awaiting_input"
    result = score_run(
        benchmark,
        state,
        profile=profile,
        phase=phase,
        error=record.error,
        duration_s=time.monotonic() - started,
    )
    statuses: dict[str, int] = {}
    for call in await runs.store.invocations(record.id):
        statuses[call.status.value] = statuses.get(call.status.value, 0) + 1
    executed = sum(statuses.get(k, 0) for k in ("succeeded", "failed", "timeout"))
    cached = statuses.get("cached", 0)
    result.tool_success_rate = round(statuses.get("succeeded", 0) / executed, 3) if executed else None
    result.duplicate_rate = round(cached / (executed + cached), 3) if executed + cached else None
    report: Report | None = state.get("report")
    return result, (report.markdown if report else None)


def summary_table(results: list[BenchmarkResult]) -> str:
    header = (
        "| Benchmark | Profile | Phase | Time (s) | LLM calls | Tool calls | Verified/extracted | "
        "Citations | Coverage | Correct | Conflict | Wrong | Missing |"
    )
    rows = [header, "|" + "---|" * 13]
    for r in results:
        rate = f" ({r.verification_rate:.0%})" if r.verification_rate is not None else ""
        coverage = f"{r.coverage_ratio:.0%}" if r.coverage_ratio is not None else "-"
        rows.append(
            f"| {r.id} | {r.profile or 'default'} | {r.phase} | {r.duration_s:.0f} | {r.usage.llm_calls} | "
            f"{r.usage.tool_calls} | {r.verified_findings}/{r.findings}{rate} | {r.citations} | {coverage} | "
            f"{r.count(FactStatus.CORRECT)} | {r.count(FactStatus.CONFLICT)} | {r.count(FactStatus.WRONG)} | "
            f"{r.count(FactStatus.MISSING)} |"
        )
    return "\n".join(rows)


def _pct(value: float | None) -> str:
    return f"{value:.0%}" if value is not None else "-"


def _mean(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return sum(present) / len(present) if present else None


def comparison_report(results: list[BenchmarkResult], *, title: str = "Benchmark comparison") -> str:
    """Markdown report comparing profiles (e.g. local vs hosted) on the same benchmarks.

    Per profile: completion, fact accuracy (correct / expected facts), wrong facts (the failure that
    matters most), verification and coverage, tool success and duplicate rates, time, tokens and cost.
    Then each benchmark side by side, fact by fact."""
    profiles = list(dict.fromkeys(r.profile or "default" for r in results))
    by_profile = {p: [r for r in results if (r.profile or "default") == p] for p in profiles}
    lines = [f"# {title}", ""]
    lines += [
        "| Profile | Runs | Completed | Fact accuracy | Correct | Conflict | Wrong | Missing | Verified | "
        "Coverage | Tool success | Duplicates | Mean time (s) | Tokens in/out | Cost (USD) |",
        "|" + "---|" * 15,
    ]
    for profile, rows in by_profile.items():
        facts = [f for r in rows for f in r.facts]
        correct = sum(f.status is FactStatus.CORRECT for f in facts)
        cost_known = all(r.usage.cost_complete for r in rows)
        cost = sum(r.usage.cost_usd for r in rows)
        lines.append(
            f"| {profile} | {len(rows)} | {sum(r.phase == 'completed' for r in rows)} | "
            f"{_pct(correct / len(facts) if facts else None)} | {correct} | "
            f"{sum(f.status is FactStatus.CONFLICT for f in facts)} | "
            f"{sum(f.status is FactStatus.WRONG for f in facts)} | "
            f"{sum(f.status is FactStatus.MISSING for f in facts)} | "
            f"{_pct(_mean([r.verification_rate for r in rows]))} | {_pct(_mean([r.coverage_ratio for r in rows]))} | "
            f"{_pct(_mean([r.tool_success_rate for r in rows]))} | {_pct(_mean([r.duplicate_rate for r in rows]))} | "
            f"{(_mean([r.duration_s for r in rows]) or 0):.0f} | "
            f"{sum(r.usage.input_tokens for r in rows)}/{sum(r.usage.output_tokens for r in rows)} | "
            f"{cost:.4f}{'' if cost_known else ' (incomplete: unpriced model)'} |"
        )
    for bench_id in dict.fromkeys(r.id for r in results):
        rows = [r for r in results if r.id == bench_id]
        lines += ["", f"## {bench_id}", ""]
        header = ["Fact", *[f"{r.profile or 'default'}" for r in rows]]
        lines += ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
        for i, fact in enumerate(rows[0].facts):
            cells = []
            for r in rows:
                f = r.facts[i] if i < len(r.facts) else None
                shown = "; ".join(f.shown) if f and f.shown else "-"
                cells.append(f"{f.status.value}: {shown}" if f else "-")
            lines.append(f"| {fact.subject} / {fact.attribute} | " + " | ".join(cells) + " |")
        errors = [f"- {r.profile or 'default'}: {r.error}" for r in rows if r.error]
        if errors:
            lines += ["", "Errors:", *errors]
    return "\n".join(lines) + "\n"
