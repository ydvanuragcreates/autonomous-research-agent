"""Research sessions: a thread of related runs. A follow-up run recalls the verified findings of the
session's earlier completed runs and researches only what is still open."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import ContainerDep, require_auth
from app.api.v1.runs import CreateRunRequest, RunSummary, start_run
from app.execution.records import SessionRecord
from app.execution.run_executor import SessionNotFoundError
from app.orchestration.state import Finding

router = APIRouter(prefix="/api/v1/sessions", tags=["sessions"], dependencies=[Depends(require_auth)])


class CreateSessionRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class SessionDetail(SessionRecord):
    runs: list[RunSummary] = Field(default_factory=list)


class FollowUpRunRequest(CreateRunRequest):
    parent_run_id: str | None = None


async def _session(container: Any, session_id: str) -> SessionRecord:
    try:
        session: SessionRecord = await container.runs.get_session(session_id)
    except SessionNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {session_id} not found") from exc
    return session


@router.post("", response_model=SessionRecord, status_code=status.HTTP_201_CREATED)
async def create_session(body: CreateSessionRequest, container: ContainerDep) -> SessionRecord:
    session: SessionRecord = await container.runs.create_session(body.title)
    return session


@router.get("", response_model=list[SessionRecord])
async def list_sessions(container: ContainerDep) -> list[SessionRecord]:
    sessions: list[SessionRecord] = await container.runs.store.list_sessions()
    return sessions


@router.get("/{session_id}", response_model=SessionDetail)
async def get_session(session_id: str, container: ContainerDep) -> SessionDetail:
    session = await _session(container, session_id)
    runs = await container.runs.all_runs(session_id)
    return SessionDetail(**session.model_dump(), runs=[RunSummary.of(r) for r in runs])


@router.get("/{session_id}/findings", response_model=list[Finding])
async def session_findings(
    session_id: str, container: ContainerDep, verified_only: bool = True
) -> list[Finding]:
    await _session(container, session_id)
    findings: list[Finding] = await container.runs.store.session_findings(session_id)
    if verified_only:
        findings = [f for f in findings if f.verified]
    return sorted(findings, key=lambda f: (f.subject, f.attribute))


@router.post("/{session_id}/runs", response_model=RunSummary, status_code=status.HTTP_202_ACCEPTED)
async def create_follow_up(session_id: str, body: FollowUpRunRequest, container: ContainerDep) -> RunSummary:
    await _session(container, session_id)
    return await start_run(container, body, session_id=session_id, parent_run_id=body.parent_run_id)
