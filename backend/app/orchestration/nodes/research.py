"""Research Agent node: executes one plan task (runs in parallel with other ready tasks).

- discover / research tasks: a bounded tool-calling loop over deterministically selected tools,
  with an **evidence gate**: when a page-fetch tool is available, a final answer given without any
  successful fetch is sent back once with candidate URLs. If the model still answers from snippets,
  the result is labelled `snippets_only` and the report says so.
- research tasks then run the **research engine** on the pages read (at most `max_pages_per_task`):
  structured fact extraction per page, verified in code against the page text (app/research).
- discover tasks additionally extract entity names, keeping only names that literally appear in what
  the tools returned (search results, page text), not merely in the model's own notes.
- analyze tasks: no tools; synthesis over the verified findings and notes of the tasks they depend on.

Tools are chosen by capability tags from configuration (`search`, `fetch`, `web`), never by name.
Sources are read from tool results' structured content using the conventional keys `url` /
`final_url` / `title` and `results[]`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.logging import get_logger
from app.llm.errors import LLMError, StructuredOutputError
from app.llm.types import Message, ToolCall
from app.llm.usage import UsageTracker
from app.orchestration import prompts
from app.orchestration.agent_loop import FINALIZE_PROMPT, render_tool_output
from app.orchestration.budgets import budget_exceeded
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.common import bullet, limits_of, structured_call, usage_delta
from app.orchestration.state import (
    DiscoveredEntities,
    Evidence,
    Finding,
    PlanTask,
    Source,
    TaskKind,
    TaskResult,
    TaskSpec,
    TaskStatus,
)
from app.research.extraction import PageText, extract_findings
from app.research.scoring import SourceScorer
from app.research.urls import canonical_url
from app.tools.base import PermissionLevel, ToolDescriptor, ToolResult
from app.tools.executor import ExecutionContext, InvocationStatus

log = get_logger(__name__)

WEB_TAGS = {"search", "fetch", "web"}
EXECUTED = {InvocationStatus.SUCCEEDED, InvocationStatus.FAILED, InvocationStatus.TIMEOUT}
MAX_NOTES_CHARS = 4000
MAX_EVIDENCE_CHARS = 60_000
MIN_PAGES_PER_TASK = 2  # research tasks read at least this many pages when candidates exist


@dataclass
class ResearchOutcome:
    result: TaskResult
    sources: dict[str, Source] = field(default_factory=dict)
    findings: dict[str, Finding] = field(default_factory=dict)
    tool_calls: int = 0
    tainted: bool = False
    evidence_text: str = ""


def make_research_task(deps: GraphDeps) -> Any:
    async def research_task(payload: dict[str, Any]) -> dict[str, Any]:
        task: PlanTask = payload["task"]
        run_id = payload["run_id"]
        usage = UsageTracker()
        deps.emit(run_id, "task_started", {"task_id": task.id, "title": task.title, "kind": task.kind.value})
        outcome: ResearchOutcome | None = None
        result: TaskResult | None = None
        error: str | None = None
        try:
            if task.kind is TaskKind.ANALYZE:
                result = await _analyze(deps, payload, task, usage)
            else:
                outcome = await _research(deps, payload, task, usage)
                result = outcome.result
                if task.kind is TaskKind.DISCOVER:
                    result.entities = await _extract_entities(
                        deps, payload, result.notes, outcome.evidence_text, usage
                    )
        except LLMError as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("task.failed", task=task.id, error=error)

        status = TaskStatus.DONE if result is not None and result.notes.strip() else TaskStatus.FAILED
        if status is TaskStatus.FAILED and error is None:
            error = "no findings produced"
        updated = task.model_copy(update={"status": status, "attempts": task.attempts + 1, "error": error})
        deps.emit(
            run_id,
            "task_completed",
            {
                "task_id": task.id,
                "status": status.value,
                "evidence": result.evidence.value if result else None,
                "sources": len(outcome.sources) if outcome else 0,
                "findings": result.findings if result else 0,
                "verified": result.verified if result else 0,
                "error": error,
            },
        )
        update: dict[str, Any] = {
            "tasks": {task.id: updated},
            "sources": outcome.sources if outcome else {},
            "findings": outcome.findings if outcome else {},
            "usage": usage_delta(usage, outcome.tool_calls if outcome else 0),
            "tainted": outcome.tainted if outcome else False,
        }
        if result is not None and status is TaskStatus.DONE:
            update["results"] = {task.id: result}
        return update

    return research_task


# ---- research loop -----------------------------------------------------------------------------


def _select_tools(deps: GraphDeps, limit: int) -> list[ToolDescriptor]:
    """Read-only tools only: research never has side effects. Write tools exist only in the action
    stage, behind approval (nodes/act.py)."""
    usable = [h.descriptor for h in deps.registry.usable() if h.descriptor.permission is PermissionLevel.READ]
    web = [d for d in usable if WEB_TAGS & set(d.capability_tags)]
    return (web or usable)[:limit]


def _task_prompt(payload: dict[str, Any], task: PlanTask) -> str:
    spec: TaskSpec | None = payload.get("task_spec")
    lines = [f"Overall objective: {payload.get('objective', '')}", f"Your task: {task.question}"]
    if spec and spec.constraints:
        lines.append(f"Constraints:\n{bullet(spec.constraints)}")
    if task.kind is TaskKind.DISCOVER and spec:
        lines.append(
            f"Find the top {spec.entity_count or 5} {spec.entity_type or 'entities'}. "
            "Name each one explicitly in your findings."
        )
    return "\n".join(lines)


def _source(
    url: str, title: Any, kind: Literal["page", "search_result"], task_id: str, scorer: SourceScorer
) -> Source:
    canonical = canonical_url(url)
    source_type, score = scorer.classify(canonical)
    return Source(
        id=Source.make_id(canonical),
        url=canonical,
        title=title if isinstance(title, str) else None,
        kind=kind,
        task_ids=[task_id],
        source_type=source_type,
        score=score,
    )


def _sources_from(
    descriptor: ToolDescriptor, result: ToolResult, task_id: str, scorer: SourceScorer
) -> tuple[list[Source], PageText | None]:
    """Sources a tool result refers to, and the page text if it was a page fetch."""
    data = result.structured or {}
    tags = set(descriptor.capability_tags)
    found: list[Source] = []
    page: PageText | None = None
    if "fetch" in tags:
        url = data.get("final_url") or data.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            source = _source(url, data.get("title"), "page", task_id, scorer)
            found.append(source)
            text = data.get("text")
            if isinstance(text, str) and text.strip():
                page = PageText(source_id=source.id, url=source.url, title=source.title, text=text)
    if "search" in tags:
        for item in data.get("results") or []:
            url = item.get("url") if isinstance(item, dict) else None
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                found.append(_source(url, item.get("title"), "search_result", task_id, scorer))
    return found, page


def rank_candidates(
    sources: dict[str, Source], pages: dict[str, PageText], subjects: list[str], scorer: SourceScorer
) -> list[str]:
    """Unread search results, best first: an entity's own site or repository outranks everything else."""
    unread = [s for s in sources.values() if s.kind == "search_result" and s.url not in pages]

    def best(source: Source) -> float:
        return max([scorer.classify(source.url, name)[1] for name in subjects] or [source.score])

    return [s.url for s in sorted(unread, key=best, reverse=True)]  # stable: search order breaks ties


def subjects_for(payload: dict[str, Any], task: PlanTask) -> list[str]:
    spec: TaskSpec | None = payload.get("task_spec")
    names = [
        *([task.entity] if task.entity else []),
        *(spec.entities if spec else []),
        *(payload.get("entities") or []),
    ]
    return list(dict.fromkeys(n for n in names if n))


async def _research(
    deps: GraphDeps, payload: dict[str, Any], task: PlanTask, usage: UsageTracker
) -> ResearchOutcome:
    limits = limits_of(payload)  # type: ignore[arg-type]
    tools = _select_tools(deps, limit=6)
    specs = [d.to_spec() for d in tools]
    fetch_tools = [d.qualified_name for d in tools if "fetch" in d.capability_tags]
    by_name = {d.qualified_name: d for d in tools}

    base_usage = payload.get("usage")
    resources = deps.resources(
        payload["run_id"],
        max_tool_calls=limits.max_tool_calls,
        used=base_usage.tool_calls if base_usage else 0,
    )
    ctx = ExecutionContext(
        run_id=payload["run_id"],
        budget=resources.budget,
        cache=resources.cache,
        task_id=task.id,
        tainted=bool(payload.get("tainted")),
        allowed_tools=frozenset(by_name),
    )
    messages = [Message.system(prompts.RESEARCH_SYSTEM), Message.user(_task_prompt(payload, task))]
    scorer = deps.scorer
    sources: dict[str, Source] = {}
    pages: dict[str, PageText] = {}
    evidence_parts: list[str] = []
    fetched = False
    nudged = False
    final: str | None = None
    steps = 0

    for step in range(limits.max_steps_per_task):
        steps = step + 1
        spent = usage_delta(usage, sum(1 for i in ctx.invocations if i.status in EXECUTED))
        reason = budget_exceeded(payload, limits, extra=spent)  # type: ignore[arg-type]
        if reason:
            log.info("task.budget_stop", task=task.id, reason=reason)
            break
        response = await deps.gateway.complete(
            messages,
            tools=specs or None,
            profile=payload.get("profile"),
            role="research",
            usage=usage,
            node="research",
        )
        messages.append(Message.assistant(response.text, response.tool_calls))
        if response.tool_calls:
            for call in response.tool_calls:
                result = await deps.executor.execute(call, ctx)
                record = ctx.invocations[-1]
                descriptor = by_name.get(call.name)
                if (
                    descriptor is not None
                    and not result.is_error
                    and record.status in {InvocationStatus.SUCCEEDED, InvocationStatus.CACHED}
                ):
                    found, page = _sources_from(descriptor, result, task.id, scorer)
                    for source in found:
                        sources[source.url] = source
                    if page is not None:
                        pages.setdefault(page.url, page)
                    if "fetch" in descriptor.capability_tags:
                        fetched = True
                    evidence_parts.append(result.content)
                deps.emit(
                    payload["run_id"],
                    "tool_call",
                    {
                        "task_id": task.id,
                        "tool": call.name,
                        "status": record.status.value,
                        "duration_ms": record.duration_ms,
                    },
                )
                messages.append(
                    Message.tool(call, render_tool_output(call.name, result), is_error=result.is_error)
                )
            continue

        if fetch_tools and not fetched and not nudged and step < limits.max_steps_per_task - 1:
            nudged = True
            candidates = rank_candidates(sources, pages, subjects_for(payload, task), scorer)[:3]
            hint = ("\nCandidate URLs from your search:\n" + bullet(candidates)) if candidates else ""
            messages.append(
                Message.user(prompts.EVIDENCE_NUDGE.format(fetch_tool=fetch_tools[0], candidates=hint))
            )
            deps.emit(payload["run_id"], "evidence_nudge", {"task_id": task.id})
            continue
        final = response.text.strip()
        break

    if final is None:
        # Step or budget limit reached mid-research: one last call to summarise what was gathered.
        messages.append(Message.user(FINALIZE_PROMPT))
        response = await deps.gateway.complete(
            messages,
            tools=specs or None,
            tool_choice="none",
            profile=payload.get("profile"),
            role="research",
            usage=usage,
            node="research_finalize",
        )
        final = response.text.strip()

    # Deterministic top-up: small models often stop after one page (or none). Read the best-ranked
    # unread search results ourselves, through the same executor (policy, budget, cache, audit).
    if task.kind is TaskKind.RESEARCH and fetch_tools and len(pages) < MIN_PAGES_PER_TASK:
        wanted = MIN_PAGES_PER_TASK - len(pages)
        for url in rank_candidates(sources, pages, subjects_for(payload, task), scorer)[: wanted + 1]:
            if len(pages) >= MIN_PAGES_PER_TASK:
                break
            spent = usage_delta(usage, sum(1 for i in ctx.invocations if i.status in EXECUTED))
            if budget_exceeded(payload, limits, extra=spent):  # type: ignore[arg-type]
                break
            call = ToolCall(id=f"auto-{len(ctx.invocations)}", name=fetch_tools[0], arguments={"url": url})
            result = await deps.executor.execute(call, ctx)
            record = ctx.invocations[-1]
            deps.emit(
                payload["run_id"],
                "tool_call",
                {
                    "task_id": task.id,
                    "tool": call.name,
                    "status": record.status.value,
                    "duration_ms": record.duration_ms,
                    "auto": True,
                },
            )
            descriptor = by_name[fetch_tools[0]]
            if not result.is_error and record.status in {InvocationStatus.SUCCEEDED, InvocationStatus.CACHED}:
                found, page = _sources_from(descriptor, result, task.id, scorer)
                for source in found:
                    sources[source.url] = source
                if page is not None:
                    pages.setdefault(page.url, page)
                    fetched = True

    page_sources = any(s.kind == "page" for s in sources.values())
    evidence = (
        Evidence.PAGES if fetched and page_sources else (Evidence.SNIPPETS_ONLY if sources else Evidence.NONE)
    )
    tool_calls = sum(1 for i in ctx.invocations if i.status in EXECUTED)
    findings: dict[str, Finding] = {}
    if task.kind is TaskKind.RESEARCH and pages:
        findings = await _extract(deps, payload, task, list(pages.values()), usage, tool_calls)
    verified = sum(f.verified for f in findings.values())
    task_result = TaskResult(
        task_id=task.id,
        notes=final[:MAX_NOTES_CHARS],
        evidence=evidence,
        source_ids=[s.id for s in sources.values()],
        steps=steps,
        pages_read=len(pages),
        findings=len(findings),
        verified=verified,
    )
    return ResearchOutcome(
        result=task_result,
        sources=sources,
        findings=findings,
        tool_calls=tool_calls,
        tainted=ctx.tainted,
        evidence_text="\n".join(evidence_parts)[:MAX_EVIDENCE_CHARS],
    )


async def _extract(
    deps: GraphDeps,
    payload: dict[str, Any],
    task: PlanTask,
    pages: list[PageText],
    usage: UsageTracker,
    tool_calls: int,
) -> dict[str, Finding]:
    limits = limits_of(payload)  # type: ignore[arg-type]
    spec: TaskSpec | None = payload.get("task_spec")
    subjects = subjects_for(payload, task)
    attributes = list(spec.attributes) if spec else []
    findings: dict[str, Finding] = {}
    failed = 0
    for page in pages[: deps.research.max_pages_per_task]:
        if budget_exceeded(payload, limits, extra=usage_delta(usage, tool_calls)):  # type: ignore[arg-type]
            break
        outcome = await extract_findings(
            deps.gateway,
            page=page,
            task_id=task.id,
            question=task.question,
            subjects=subjects,
            attributes=attributes,
            scorer=deps.scorer,
            config=deps.research,
            profile=payload.get("profile"),
            usage=usage,
        )
        failed += outcome.failed_chunks
        for finding in outcome.findings:
            if finding.id not in findings or (finding.verified and not findings[finding.id].verified):
                findings[finding.id] = finding
    deps.emit(
        payload["run_id"],
        "findings_extracted",
        {
            "task_id": task.id,
            "pages": min(len(pages), deps.research.max_pages_per_task),
            "findings": len(findings),
            "verified": sum(f.verified for f in findings.values()),
            "failed_chunks": failed,
        },
    )
    return findings


# ---- analysis & discovery ----------------------------------------------------------------------


async def _analyze(
    deps: GraphDeps, payload: dict[str, Any], task: PlanTask, usage: UsageTracker
) -> TaskResult:
    notes = payload.get("dependency_notes") or {}
    facts: list[Finding] = payload.get("dependency_findings") or []
    blocks = [f"### {title}\n{text[:2500]}" for title, text in notes.values()]
    fact_lines = [f"- {f.subject} | {f.attribute}: {f.value} ({f.url})" for f in facts[:60]]
    content = (
        f"Objective: {payload.get('objective', '')}\nQuestion: {task.question}\n\n"
        + ("Verified findings:\n" + "\n".join(fact_lines) + "\n\n" if fact_lines else "")
        + ("Research notes (unverified):\n\n" + "\n\n".join(blocks) if blocks else "(no notes available)")
    )
    response = await deps.gateway.complete(
        [Message.system(prompts.ANALYZE_SYSTEM), Message.user(content)],
        profile=payload.get("profile"),
        role="analyze",
        usage=usage,
        node="analyze",
    )
    return TaskResult(
        task_id=task.id, notes=response.text.strip()[:MAX_NOTES_CHARS], evidence=Evidence.NONE, steps=1
    )


def appears_in(name: str, text: str) -> bool:
    return name.strip().lower() in text.lower()


async def _extract_entities(
    deps: GraphDeps, payload: dict[str, Any], notes: str, evidence: str, usage: UsageTracker
) -> list[str]:
    spec: TaskSpec | None = payload.get("task_spec")
    count = (spec.entity_count if spec else None) or 5
    try:
        found = await structured_call(
            deps,
            payload,  # type: ignore[arg-type]
            [
                Message.system(
                    prompts.DISCOVER_EXTRACT_SYSTEM.format(
                        entity_type=(spec.entity_type if spec else None) or "entities", count=count
                    )
                ),
                Message.user(notes),
            ],
            DiscoveredEntities,
            role="extract",
            node="discover_extract",
            usage=usage,
        )
    except StructuredOutputError:
        return []
    # The names must occur in what the tools returned, not just in the model's own summary.
    names = [n.strip() for n in found.entities if n.strip() and appears_in(n, evidence)]
    return list(dict.fromkeys(names))[:count]
