"""Evaluation Agent: decides whether another research round is needed.

Deterministic checks (failed tasks, snippet-only evidence, no sources) are combined with an LLM
judgement of completeness. The loop is bounded by `max_rounds`, the task cap and the run budgets.
"""

from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.llm.errors import StructuredOutputError
from app.llm.types import Message
from app.llm.usage import UsageTracker
from app.orchestration import prompts
from app.orchestration.budgets import budget_exceeded
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.common import clip, emit, limits_of, structured_call, usage_delta
from app.orchestration.state import (
    CellStatus,
    Coverage,
    Evaluation,
    EvaluationVerdict,
    Evidence,
    Gap,
    GapItem,
    PlanTask,
    ResearchState,
    TaskKind,
    TaskStatus,
)
from app.research.coverage import build_coverage, verification_rate

log = get_logger(__name__)

GAP_QUESTION_MAX = 300  # matches the GapItem.question schema bound
EVALUATION_FAILED = "Automatic evaluation failed; no further research round was attempted."


def deterministic_issues(state: ResearchState) -> list[str]:
    tasks = state.get("tasks", {})
    results = state.get("results", {})
    issues = []
    for task in tasks.values():
        if task.status is TaskStatus.FAILED:
            issues.append(f"Task failed: {task.title} ({task.error or 'unknown error'})")
        elif task.status is TaskStatus.BLOCKED:
            issues.append(f"Task blocked by a failed dependency: {task.title}")
        elif task.id in results and task.kind is not TaskKind.ANALYZE:
            if results[task.id].evidence is Evidence.SNIPPETS_ONLY:
                issues.append(f"Only search snippets, no source pages, support: {task.title}")
            elif results[task.id].evidence is Evidence.NONE:
                issues.append(f"No external sources support: {task.title}")
    if not any(s.kind == "page" for s in state.get("sources", {}).values()):
        issues.append("No source page was read in this run.")
    return issues


def distinct_gaps(gaps: list[GapItem]) -> list[GapItem]:
    """Drop blank and repeated gap questions. Questions at the schema bound were cut by the decoder,
    so they are marked as truncated."""
    seen: set[str] = set()
    out: list[GapItem] = []
    for gap in gaps:
        key = " ".join(gap.question.lower().split())
        if not key or key in seen:
            continue
        seen.add(key)
        question = gap.question.strip()
        if len(gap.question) >= GAP_QUESTION_MAX:
            question = clip(question, GAP_QUESTION_MAX, truncated=True)
        out.append(gap.model_copy(update={"question": question}))
    return out


def matrix_axes(state: ResearchState) -> tuple[list[str], list[str]]:
    """The entities x attributes the user asked about (empty when the request is open-ended)."""
    spec = state.get("task_spec")
    subjects = list((spec.entities if spec else []) or state.get("entities", []))
    attributes = list(spec.attributes) if spec else []
    return subjects, attributes


def current_coverage(deps: GraphDeps, state: ResearchState) -> Coverage | None:
    subjects, attributes = matrix_axes(state)
    if not subjects or not attributes:
        return None
    return build_coverage(
        subjects,
        attributes,
        state.get("findings", {}).values(),
        min_score=deps.research.covered_min_score,
    )


_GAP_ORDER = (CellStatus.MISSING, CellStatus.CONFLICT, CellStatus.WEAK)


def coverage_gaps(coverage: Coverage, tasks: dict[str, PlanTask], limit: int = 3) -> list[Gap]:
    """Targeted questions for missing, conflicting and weak cells; each cell is targeted at most once."""
    targeted = {(t.entity, t.attribute) for t in tasks.values() if t.attribute}
    gaps: list[Gap] = []
    for status in _GAP_ORDER:
        for cell in coverage.cells:
            if cell.status is not status or (cell.subject, cell.attribute) in targeted:
                continue
            if status is CellStatus.MISSING:
                question = f"What is the {cell.attribute} of {cell.subject}? Prefer the official website or documentation."
                reason = "no verified finding"
            elif status is CellStatus.CONFLICT:
                question = (
                    f"What is the {cell.attribute} of {cell.subject}? Sources disagree "
                    f"({' vs '.join(cell.values[:3])}); find the official, current source."
                )
                reason = "conflicting values"
            else:
                question = (
                    f"What is the {cell.attribute} of {cell.subject}? Confirm it from an official source."
                )
                reason = "only low-authority sources"
            gaps.append(Gap(question=question, reason=reason, subject=cell.subject, attribute=cell.attribute))
            if len(gaps) >= limit:
                return gaps
    return gaps


def make_evaluate(deps: GraphDeps) -> Any:
    async def evaluate(state: ResearchState) -> dict[str, Any]:
        usage = UsageTracker()
        round_ = state.get("round", 1)
        issues = deterministic_issues(state)
        stop_reason = state.get("stop_reason") or budget_exceeded(state, limits_of(state))
        findings = state.get("findings", {}).values()
        rate = verification_rate(findings)
        if rate is not None and rate < 0.5 and len(state.get("findings", {})) >= 3:
            issues.append(f"Only {rate:.0%} of extracted findings could be verified against their sources.")
        coverage = current_coverage(deps, state)

        if coverage is not None:
            # Deterministic: the coverage matrix decides sufficiency and the next questions.
            gaps = coverage_gaps(coverage, state.get("tasks", {}))
            sufficient = coverage.count(CellStatus.MISSING) == 0 and coverage.count(CellStatus.CONFLICT) == 0
        else:
            verdict = EvaluationVerdict(sufficient=False, gaps=[])
            if stop_reason is None:
                verdict = await _llm_verdict(deps, state, issues, usage)
            gaps = [Gap(question=g.question, reason=g.reason) for g in distinct_gaps(verdict.gaps)[:3]]
            sufficient = verdict.sufficient

        evaluation = Evaluation(
            round=round_,
            sufficient=sufficient,
            gaps=gaps,
            issues=issues,
            coverage=coverage,
            verification_rate=rate,
        )
        emit(
            deps,
            state,
            "evaluation",
            round=round_,
            sufficient=evaluation.sufficient,
            gaps=[g.question for g in evaluation.gaps],
            issues=issues,
            coverage=round(coverage.ratio, 3) if coverage else None,
            verification_rate=rate,
        )
        update: dict[str, Any] = {"evaluation": evaluation, "usage": usage_delta(usage)}
        if stop_reason and not state.get("stop_reason"):
            update["stop_reason"] = stop_reason
        return update

    return evaluate


async def _llm_verdict(
    deps: GraphDeps, state: ResearchState, issues: list[str], usage: UsageTracker
) -> EvaluationVerdict:
    tasks = state.get("tasks", {})
    notes = [
        f"### {tasks[tid].title}\n{res.notes[:1200]}"
        for tid, res in state.get("results", {}).items()
        if tid in tasks
    ]
    content = (
        f"Objective: {state.get('objective', '')}\n\nResearch notes so far:\n\n"
        + ("\n\n".join(notes) if notes else "(no notes)")
        + ("\n\nKnown issues:\n" + "\n".join(f"- {i}" for i in issues) if issues else "")
    )
    try:
        return await structured_call(
            deps,
            state,
            [Message.system(prompts.EVALUATE_SYSTEM), Message.user(content)],
            EvaluationVerdict,
            role="evaluate",
            node="evaluate",
            usage=usage,
        )
    except StructuredOutputError as exc:
        log.warning("evaluate.failed", error=str(exc))
        issues.append(EVALUATION_FAILED)
        return EvaluationVerdict(sufficient=False, gaps=[])


def route_evaluate(state: ResearchState) -> str:
    limits = limits_of(state)
    evaluation = state.get("evaluation")
    if state.get("stop_reason") or evaluation is None:
        return "report"
    retryable = any(t.status is TaskStatus.FAILED and t.attempts < 2 for t in state.get("tasks", {}).values())
    if evaluation.sufficient and not retryable:
        return "report"
    if not evaluation.gaps and not retryable:
        return "report"
    if state.get("round", 1) >= limits.max_rounds:
        return "report"
    if len(state.get("tasks", {})) >= limits.max_total_tasks and not retryable:
        return "report"
    return "replan"
