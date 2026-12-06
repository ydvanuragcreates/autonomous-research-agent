"""Audit log and run metrics (architecture §12)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.api.deps import ContainerDep, require_auth
from app.execution.metrics import MetricsSummary, RunMetrics, run_metrics, summarise
from app.execution.records import AuditEntry

router = APIRouter(prefix="/api/v1", tags=["observability"], dependencies=[Depends(require_auth)])


@router.get("/audit", response_model=list[AuditEntry])
async def audit_log(
    container: ContainerDep, run_id: str | None = None, limit: int = Query(default=100, ge=1, le=1000)
) -> list[AuditEntry]:
    """Newest first. The log is append-only (enforced by a database trigger in Postgres)."""
    entries: list[AuditEntry] = await container.runs.store.audit_entries(run_id=run_id, limit=limit)
    return entries


class MetricsOut(BaseModel):
    summary: MetricsSummary
    runs: list[RunMetrics]


@router.get("/metrics/runs", response_model=MetricsOut)
async def run_metrics_endpoint(
    container: ContainerDep, limit: int = Query(default=50, ge=1, le=500)
) -> MetricsOut:
    """Per-run tokens, cost, duration, tool success and duplicate rates, verification and coverage,
    for the most recent runs, and their totals."""
    stats = await container.runs.store.run_stats(limit)
    rows = [run_metrics(s) for s in stats]
    return MetricsOut(summary=summarise(rows, stats), runs=rows)
