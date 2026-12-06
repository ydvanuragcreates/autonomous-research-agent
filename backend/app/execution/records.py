"""Run and session records: what the run store persists about a run, outside its graph checkpoint."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from app.orchestration.budgets import RunLimits


class RunPhase(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_INPUT = "awaiting_input"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_PHASES = frozenset({RunPhase.COMPLETED, RunPhase.FAILED, RunPhase.CANCELLED})
UNFINISHED_PHASES = frozenset({RunPhase.QUEUED, RunPhase.RUNNING})


def _now() -> datetime:
    return datetime.now(UTC)


class SessionRecord(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    title: str
    created_at: datetime = Field(default_factory=_now)


class RunRecord(BaseModel):
    id: str
    objective: str
    session_id: str | None = None
    parent_run_id: str | None = None
    profile: str | None = None
    limits: RunLimits
    phase: RunPhase = RunPhase.QUEUED
    awaiting: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None
    # Split mode (api + worker, ADR-0013): the api queues work for the worker in the run row itself.
    # `resume` holds the value for the run's pending interrupt ({"value": ...}); `cancel_requested`
    # asks the worker to stop the run. Neither is overwritten by `save_run`: they have their own,
    # atomic store methods, so a worker saving a stale copy cannot lose a request.
    resume: dict[str, Any] | None = None
    cancel_requested: bool = False


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"  # the run ended (e.g. cancelled) before a decision


class ApprovalRecord(BaseModel):
    """A side-effecting tool call waiting for, or decided by, a human. The id is the idempotency key
    (derived from run, action and arguments), so re-raising the same interrupt never duplicates it."""

    id: str
    run_id: str
    action_id: str
    tool: str
    permission: str
    arguments: dict[str, Any]  # as shown to the reviewer (sensitive keys masked)
    summary: str
    reason: str  # why approval is required
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_by: str | None = None
    decision_reason: str | None = None
    created_at: datetime = Field(default_factory=_now)
    decided_at: datetime | None = None


class AuditEntry(BaseModel):
    """Append-only record of who did what. Details never contain secrets (they are redacted)."""

    id: int | None = None  # assigned by the store
    ts: datetime = Field(default_factory=_now)
    actor: str  # "user", "system" or "agent"
    event: str  # e.g. "run.created", "approval.decided"
    run_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
