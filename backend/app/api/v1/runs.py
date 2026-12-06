"""Research run endpoints.

Runs execute asynchronously: `POST /runs` returns 202 immediately. Clients follow progress with
`GET /runs/{id}/stream` (Server-Sent Events, resumable with `Last-Event-ID`) or by polling
`GET /runs/{id}/events?after=<seq>`, and read results from `GET /runs/{id}`. Every run belongs to a
session; `POST /runs` without a `session_id` creates one (see sessions.py for follow-up runs).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app.api.deps import ContainerDep, require_auth
from app.core.logging import redact
from app.execution.records import TERMINAL_PHASES
from app.execution.run_executor import (
    RunEvent,
    RunNotFoundError,
    RunPhase,
    RunRecord,
    RunStateError,
    SessionNotFoundError,
)
from app.orchestration.budgets import RunLimits
from app.orchestration.state import ActionProposal, Coverage, Finding, Report, UsageDelta
from app.reporting.export import ExportMeta, find_fonts, to_html, to_pdf

router = APIRouter(prefix="/api/v1/runs", tags=["runs"], dependencies=[Depends(require_auth)])


class RunOptions(BaseModel):
    """The run limits a client may set. Unset fields use server defaults."""

    max_rounds: int | None = Field(default=None, ge=1, le=5)
    max_tool_calls: int | None = Field(default=None, ge=1, le=200)
    max_parallel_tasks: int | None = Field(default=None, ge=1, le=8)
    max_cost_usd: float | None = Field(default=None, ge=0, le=50)
    max_wall_time_s: float | None = Field(default=None, gt=0, le=3600)
    allow_clarification: bool | None = None


class CreateRunRequest(BaseModel):
    objective: str = Field(min_length=1, max_length=8000)
    profile: str | None = None
    session_id: str | None = None
    options: RunOptions = Field(default_factory=RunOptions)


class RunSummary(BaseModel):
    id: str
    session_id: str | None
    parent_run_id: str | None
    objective: str
    phase: RunPhase
    awaiting: dict[str, Any] | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, record: RunRecord) -> RunSummary:
        return cls(**record.model_dump(include=set(cls.model_fields)))


class TaskOut(BaseModel):
    id: str
    title: str
    question: str = ""  # what the task must find out (the planner's wording)
    kind: str
    status: str
    depends_on: list[str]
    round: int
    evidence: str | None = None
    error: str | None = None
    entity: str | None = None
    attribute: str | None = None  # set on tasks that target one coverage cell
    attempts: int = 0


class SourceOut(BaseModel):
    id: str
    url: str
    title: str | None
    kind: str
    source_type: str
    score: float  # reliability from the site's type (official, reference, press, community), not relevance
    task_ids: list[str] = Field(default_factory=list)  # the tasks that found it


class RunDetail(RunSummary):
    profile: str | None
    limits: RunLimits
    task_spec: dict[str, Any] | None = None
    round: int = 0
    tasks: list[TaskOut] = Field(default_factory=list)
    sources: list[SourceOut] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    coverage: Coverage | None = None
    usage: UsageDelta = Field(default_factory=UsageDelta)
    stop_reason: str | None = None
    report: Report | None = None
    actions: list[ActionProposal] = Field(default_factory=list)


async def _get(container: Any, run_id: str) -> RunRecord:
    try:
        record: RunRecord = await container.runs.get(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {run_id} not found") from exc
    return record


async def start_run(
    container: Any, body: CreateRunRequest, *, session_id: str | None, parent_run_id: str | None = None
) -> RunSummary:
    if body.profile is not None and body.profile not in container.gateway.config.profiles:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown profile '{body.profile}'")
    overrides = body.options.model_dump(exclude_none=True)
    limits = RunLimits().model_copy(update=overrides)
    try:
        record = await container.runs.start(
            body.objective,
            limits=limits,
            profile=body.profile,
            session_id=session_id,
            parent_run_id=parent_run_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {session_id} not found") from exc
    except RunNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Run {parent_run_id} not found") from exc
    except RunStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return RunSummary.of(record)


@router.post("", response_model=RunSummary, status_code=status.HTTP_202_ACCEPTED)
async def create_run(body: CreateRunRequest, container: ContainerDep) -> RunSummary:
    return await start_run(container, body, session_id=body.session_id)


@router.get("", response_model=list[RunSummary])
async def list_runs(container: ContainerDep) -> list[RunSummary]:
    return [RunSummary.of(r) for r in await container.runs.all_runs()]


@router.get("/{run_id}", response_model=RunDetail)
async def get_run(run_id: str, container: ContainerDep) -> RunDetail:
    record = await _get(container, run_id)
    state = await container.runs.state(run_id)
    results = state.get("results", {})
    spec = state.get("task_spec")
    return RunDetail(
        **RunSummary.of(record).model_dump(),
        profile=record.profile,
        limits=record.limits,
        task_spec=spec.model_dump() if spec is not None else None,
        round=state.get("round", 0),
        tasks=[
            TaskOut(
                id=t.id,
                title=t.title,
                question=t.question,
                kind=t.kind.value,
                status=t.status.value,
                depends_on=t.depends_on,
                round=t.round,
                evidence=results[t.id].evidence.value if t.id in results else None,
                error=t.error,
                entity=t.entity,
                attribute=t.attribute,
                attempts=t.attempts,
            )
            for t in state.get("tasks", {}).values()
        ],
        sources=[
            SourceOut(
                id=s.id,
                url=s.url,
                title=s.title,
                kind=s.kind,
                source_type=s.source_type.value,
                score=s.score,
                task_ids=s.task_ids,
            )
            for s in state.get("sources", {}).values()
        ],
        findings=sorted(
            state.get("findings", {}).values(), key=lambda f: (f.subject, f.attribute, not f.verified)
        ),
        coverage=evaluation.coverage if (evaluation := state.get("evaluation")) else None,
        usage=state.get("usage") or UsageDelta(),
        stop_reason=state.get("stop_reason"),
        report=state.get("report"),
        actions=[
            a.model_copy(update={"arguments": redact(a.arguments)})
            for a in (state.get("actions") or {}).values()
        ],
    )


@router.get("/{run_id}/events", response_model=list[RunEvent])
async def get_events(
    run_id: str, container: ContainerDep, after: int = Query(default=0, ge=0)
) -> list[RunEvent]:
    await _get(container, run_id)
    events: list[RunEvent] = await container.runs.events(run_id, after)
    return events


STREAM_POLL_S = 0.5
STREAM_KEEPALIVE_S = 15.0


@router.get("/{run_id}/stream")
async def stream_events(
    run_id: str,
    request: Request,
    container: ContainerDep,
    after: int = Query(default=0, ge=0),
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    """Server-Sent Events. Each event's `id` is its sequence number, so a reconnecting client (or
    EventSource, automatically) resumes with `Last-Event-ID`. The stream ends after the run reaches a
    terminal phase or waits for input."""
    await _get(container, run_id)
    if last_event_id and last_event_id.isdigit():
        after = max(after, int(last_event_id))

    async def generate() -> AsyncIterator[str]:
        seen = after
        idle = 0.0
        while not await request.is_disconnected():
            events: list[RunEvent] = await container.runs.events(run_id, seen)
            for event in events:
                seen = event.seq
                body = json.dumps(
                    {"seq": event.seq, "ts": event.ts.isoformat(), "data": event.data}, default=str
                )
                yield f"id: {event.seq}\nevent: {event.type}\ndata: {body}\n\n"
            record = await container.runs.get(run_id)
            if not events and (record.phase in TERMINAL_PHASES or record.phase is RunPhase.AWAITING_INPUT):
                yield f"event: end\ndata: {json.dumps({'phase': record.phase.value})}\n\n"
                return
            idle = 0.0 if events else idle + STREAM_POLL_S
            if idle >= STREAM_KEEPALIVE_S:
                idle = 0.0
                yield ": keep-alive\n\n"
            await asyncio.sleep(STREAM_POLL_S)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class ToolCallOut(BaseModel):
    id: str
    tool: str
    status: str
    args_hash: str
    attempts: int
    duration_ms: int
    error: str | None
    started_at: datetime


@router.get("/{run_id}/tool-calls", response_model=list[ToolCallOut])
async def list_tool_calls(run_id: str, container: ContainerDep) -> list[ToolCallOut]:
    """The run's tool-invocation audit trail (status `cached` marks a call answered from the cache)."""
    await _get(container, run_id)
    records = await container.runs.store.invocations(run_id)
    return [ToolCallOut.model_validate(r.model_dump()) for r in records]


class ClarificationAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)


@router.post("/{run_id}/clarification", response_model=RunSummary, status_code=status.HTTP_202_ACCEPTED)
async def answer_clarification(run_id: str, body: ClarificationAnswer, container: ContainerDep) -> RunSummary:
    await _get(container, run_id)
    try:
        record = await container.runs.answer_clarification(run_id, body.answer)
    except RunStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return RunSummary.of(record)


@router.post("/{run_id}/cancel", response_model=RunSummary)
async def cancel_run(run_id: str, container: ContainerDep) -> RunSummary:
    await _get(container, run_id)
    return RunSummary.of(await container.runs.cancel(run_id))


REPORT_TYPES = {
    "md": ("text/markdown; charset=utf-8", "md"),
    "html": ("text/html; charset=utf-8", "html"),
    "pdf": ("application/pdf", "pdf"),
}


@router.get("/{run_id}/report")
async def download_report(
    run_id: str,
    container: ContainerDep,
    format: Annotated[Literal["md", "html", "pdf"], Query()] = "md",
) -> Response:
    """The final report as Markdown, standalone HTML or PDF (see app/reporting/export.py for how the
    untrusted report text is made safe)."""
    record = await _get(container, run_id)
    report = (await container.runs.state(run_id)).get("report")
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not ready")
    media_type, extension = REPORT_TYPES[format]
    meta = ExportMeta(
        run_id=run_id,
        generated_at=record.finished_at or datetime.now(UTC),
        is_partial=report.is_partial,
        warnings=tuple(report.warnings),
    )
    content: str | bytes = report.markdown
    if format == "html":
        content = to_html(report.markdown, meta)
    elif format == "pdf":
        fonts = find_fonts(container.settings.report_pdf_font_dir)
        content = await asyncio.to_thread(to_pdf, report.markdown, meta, fonts=fonts)
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="research-{run_id[:8]}.{extension}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
