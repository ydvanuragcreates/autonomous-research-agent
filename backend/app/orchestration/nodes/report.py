"""Report Generation Agent.

Facts come only from **verified findings** (ADR-0002); code owns everything that must be exact:
- The comparison table is built from the coverage matrix: every cell is a verified value with its
  citations, a conflict showing both values, or "Not found in sources reviewed".
- The LLM writes the summary, analysis and conclusions from labelled verified findings and cites the
  labels (`[F3]`). Code maps labels to numbered sources, drops invented markers, and counts
  paragraphs of substance without a citation.
- Unverified findings never appear as facts: they are listed separately with the reason.
- Sources, coverage, limitations and generation notes are generated from state.
- If the model call fails, the narrative is replaced by a findings list built in code.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from app.core.logging import get_logger
from app.llm.errors import LLMError
from app.llm.types import Message
from app.llm.usage import UsageTracker
from app.orchestration import prompts
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.common import clip, emit, limits_of, usage_delta
from app.orchestration.nodes.evaluate import EVALUATION_FAILED, current_coverage
from app.orchestration.state import (
    CellStatus,
    Coverage,
    Evidence,
    Finding,
    Report,
    ReportMetrics,
    ResearchState,
    RunStatus,
    TaskKind,
    TaskStatus,
)
from app.research.coverage import verification_rate
from app.research.report_builder import (
    SourceNumbering,
    comparison_table,
    convert_citations,
    findings_digest,
    insert_after_first_section,
    label_findings,
    strip_model_extras,
    uncited_units,
)

log = get_logger(__name__)

MAX_UNVERIFIED_LISTED = 10
CITATION_MARKER = re.compile(r"\[\d{1,3}\]")
MAX_ALSO_CONSULTED = 12


def limitations(state: ResearchState, coverage: Coverage | None) -> list[str]:
    lines: list[str] = []
    limits = limits_of(state)
    if reason := state.get("stop_reason"):
        lines.append(f"Research stopped early: {reason}.")
    tasks = state.get("tasks", {})
    results = state.get("results", {})
    for task in tasks.values():
        if task.status is TaskStatus.FAILED:
            lines.append(f"Not researched (task failed): {task.title}.")
        elif task.status is TaskStatus.BLOCKED:
            lines.append(f"Not researched (dependency failed): {task.title}.")
        elif task.status is TaskStatus.PENDING:
            lines.append(f"Not researched (stopped before it ran): {task.title}.")
        elif task.id in results and task.kind is TaskKind.RESEARCH:
            if results[task.id].evidence is Evidence.SNIPPETS_ONLY:
                lines.append(f"No source page was read for: {task.title}.")
            elif results[task.id].evidence is Evidence.NONE:
                lines.append(f"No external sources found: {task.title}.")
    if coverage is not None:
        missing = [c for c in coverage.cells if c.status is CellStatus.MISSING]
        if missing:
            lines.append(
                "No verified information for: "
                + "; ".join(f"{c.subject} ({c.attribute})" for c in missing[:12])
                + ("; ..." if len(missing) > 12 else "")
                + "."
            )
    evaluation = state.get("evaluation")
    if evaluation and EVALUATION_FAILED in evaluation.issues:
        lines.append("The completeness check could not run, so no follow-up research round was attempted.")
    if evaluation and not evaluation.sufficient:
        if coverage is None:
            for gap in evaluation.gaps:
                lines.append(f"Open question: {gap.question}")
        if state.get("round", 1) >= limits.max_rounds and evaluation.gaps:
            lines.append(f"The research-round limit ({limits.max_rounds}) was reached.")
    lines.append(
        "Facts are reported only where the quoted sentence was found in the source page. This confirms "
        "the source says it, not that the source is correct or current."
    )
    return lines


def _fallback_body(labelled: dict[str, Finding], numbering: SourceNumbering) -> str:
    by_subject: dict[str, list[Finding]] = defaultdict(list)
    for finding in labelled.values():
        by_subject[finding.subject].append(finding)
    lines = [
        "## Executive summary",
        "",
        "Automatic summary unavailable; verified findings are listed below.",
        "",
    ]
    lines.append("## Verified findings")
    for subject, items in by_subject.items():
        lines.append(f"\n### {subject}")
        lines.extend(f"- {f.attribute}: {f.value} {numbering.cite([f])}" for f in items)
    return "\n".join(lines)


def _unverified_section(findings: list[Finding]) -> str | None:
    items = [f for f in findings if not f.verified]
    if not items:
        return None
    seen: set[tuple[str, str, str]] = set()
    lines = []
    for f in sorted(items, key=lambda f: -f.quote_score):
        key = (f.subject.lower(), f.attribute.lower(), f.value.lower())
        if key in seen:
            continue
        seen.add(key)
        lines.append(
            f"- {f.subject}, {f.attribute}: {clip(f.value, 80)} ({f.reason or 'unverified'}; <{f.url}>)"
        )
        if len(lines) >= MAX_UNVERIFIED_LISTED:
            break
    more = len(items) - len(lines)
    return (
        "## Unverified claims\n\nExtracted from pages but not confirmed by the page text. Not used above."
        + "\n\n"
        + "\n".join(lines)
        + (f"\n- ...and {more} more" if more > 0 else "")
    )


def make_report(deps: GraphDeps) -> Any:
    async def report(state: ResearchState) -> dict[str, Any]:
        usage = UsageTracker()
        tasks = state.get("tasks", {})
        findings = list(state.get("findings", {}).values())
        sources = state.get("sources", {})
        labelled = label_findings(findings)
        coverage = current_coverage(deps, state)
        numbering = SourceNumbering(sources)
        spec = state.get("task_spec")
        warnings: list[str] = []

        table = (
            comparison_table(coverage, {f.id: f for f in findings}, numbering)
            if coverage is not None
            else None
        )

        used: set[str] = set()
        if labelled:
            analysis_notes = [
                f"### {tasks[tid].title}\n{clip(res.notes, 1500)}"
                for tid, res in state.get("results", {}).items()
                if tid in tasks and tasks[tid].kind is TaskKind.ANALYZE
            ]
            gaps = (
                [
                    f"{c.subject} ({c.attribute}): {c.status.value}"
                    for c in coverage.cells
                    if c.status in {CellStatus.MISSING, CellStatus.CONFLICT}
                ]
                if coverage
                else []
            )
            content = (
                f"Objective: {state.get('objective', '')}\n"
                + (f"Aspects to cover: {', '.join(spec.attributes)}\n" if spec and spec.attributes else "")
                + "\nVerified findings:\n"
                + findings_digest(labelled)
                + ("\n\nGaps and conflicts:\n" + "\n".join(f"- {g}" for g in gaps) if gaps else "")
                + (
                    "\n\nAnalyst notes (derived from the findings; cite the findings, not the notes):\n\n"
                    + "\n\n".join(analysis_notes)
                    if analysis_notes
                    else ""
                )
            )
            try:
                response = await deps.gateway.complete(
                    [Message.system(prompts.REPORT_SYSTEM), Message.user(content)],
                    profile=state.get("profile"),
                    role="write",
                    usage=usage,
                    node="report",
                )
                body = strip_model_extras(response.text)
            except LLMError as exc:
                log.warning("report.llm_failed", error=str(exc))
                warnings.append(
                    f"Report writing failed ({type(exc).__name__}); verified findings are listed instead."
                )
                body = ""
            if body:
                body, used, citation_warnings = convert_citations(body, labelled, numbering)
                warnings.extend(citation_warnings)
            else:
                if not warnings:
                    warnings.append(
                        "The model returned an empty report; verified findings are listed instead."
                    )
                body = _fallback_body(labelled, numbering)
                used = set(labelled)
        else:
            body = (
                "## Executive summary\n\nNo finding could be verified against the pages that were read, so this "
                "report draws no conclusions. Unverified claims are listed below for follow-up."
            )

        uncited = uncited_units(body)
        if uncited:
            warnings.append(f"{uncited} paragraph(s) or list item(s) in the narrative carry no citation.")

        if table is not None:
            body = insert_after_first_section(body, "## Comparison\n\n" + table)
        parts = [
            f"# {clip(spec.goal if spec and spec.goal else state.get('objective', 'Research report'), 120)}",
            body,
        ]
        if section := _unverified_section(findings):
            parts.append(section)

        rate = verification_rate(findings)
        coverage_lines = [
            f"- Findings extracted: {len(findings)}; verified: {len(labelled)}"
            + (f" ({rate:.0%})" if rate is not None else "")
        ]
        if coverage is not None:
            coverage_lines.append(
                f"- Comparison cells with verified information: {coverage.count(CellStatus.COVERED) + coverage.count(CellStatus.WEAK)}"
                f" of {len(coverage.cells)}; conflicting: {coverage.count(CellStatus.CONFLICT)}; "
                f"low-authority only: {coverage.count(CellStatus.WEAK)}"
            )
        parts.append("## Coverage\n\n" + "\n".join(coverage_lines))

        entries = numbering.entries()
        # A source's type depends on whom it is about (a project's own repo is primary for that
        # project): label it by the best-scored verified finding that cites it.
        source_label: dict[str, str] = {}
        for f in sorted(labelled.values(), key=lambda f: f.source_score):
            source_label[f.source_id] = f"{f.source_type.value} for {f.subject}"
        if entries:
            parts.append(
                "## Sources\n\n"
                + "\n".join(
                    f"{i}. [{(s.title if s and s.title else None) or (s.url if s else sid)}]({s.url if s else ''})"
                    f" ({source_label.get(sid, s.source_type.value if s else 'unknown')})"
                    for i, s, sid in entries
                )
            )
        cited_ids = set(numbering.order)
        consulted = [s for s in sources.values() if s.kind == "page" and s.id not in cited_ids][
            :MAX_ALSO_CONSULTED
        ]
        if consulted:
            parts.append(
                "## Also consulted\n\n" + "\n".join(f"- [{s.title or s.url}]({s.url})" for s in consulted)
            )
        parts.append("## Limitations\n\n" + "\n".join(f"- {line}" for line in limitations(state, coverage)))
        if warnings:
            parts.append("## Report generation notes\n\n" + "\n".join(f"- {w}" for w in warnings))
        markdown = "\n\n".join(parts) + "\n"

        evaluation = state.get("evaluation")
        is_partial = bool(
            state.get("stop_reason")
            or any(t.status is not TaskStatus.DONE for t in tasks.values())
            or (evaluation is not None and not evaluation.sufficient)
        )
        metrics = ReportMetrics(
            findings=len(findings),
            verified_findings=len(labelled),
            verification_rate=rate,
            cited_findings=len(used),
            citations=len(CITATION_MARKER.findall(body)),
            uncited_paragraphs=uncited,
            coverage_ratio=round(coverage.ratio, 3) if coverage else None,
            conflicts=coverage.count(CellStatus.CONFLICT) if coverage else 0,
        )
        result = Report(
            markdown=markdown,
            cited_source_ids=list(numbering.order),
            is_partial=is_partial,
            warnings=warnings,
            metrics=metrics,
        )
        emit(
            deps,
            state,
            "report_ready",
            is_partial=is_partial,
            metrics=metrics.model_dump(),
            warnings=warnings,
        )
        deps.release(state.get("run_id", ""))
        return {"report": result, "status": RunStatus.COMPLETED, "usage": usage_delta(usage)}

    return report
