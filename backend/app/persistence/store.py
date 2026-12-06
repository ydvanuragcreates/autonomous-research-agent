"""Run store: sessions, run records, tool-invocation journal, approvals, audit log and run results.

`MemoryRunStore` backs tests and Docker-free development; `PostgresRunStore` is the durable one.
Both implement the same protocol, and the shared contract tests run against both.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.logging import redact
from app.execution.metrics import RunStats
from app.execution.records import (
    TERMINAL_PHASES,
    UNFINISHED_PHASES,
    ApprovalRecord,
    ApprovalStatus,
    AuditEntry,
    RunPhase,
    RunRecord,
    SessionRecord,
)
from app.orchestration.budgets import RunLimits
from app.orchestration.state import Finding, PlanTask, Report, ReportMetrics, Source, UsageDelta
from app.persistence.models import (
    ApprovalRow,
    AuditRow,
    FindingRow,
    PlanTaskRow,
    ReportRow,
    RunRow,
    SessionRow,
    SourceRow,
    ToolInvocationRow,
)
from app.tools.executor import ToolInvocationRecord


@dataclass
class RunResults:
    tasks: list[PlanTask] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    report: Report | None = None
    usage: UsageDelta | None = None
    stop_reason: str | None = None


@dataclass
class Recall:
    """What earlier runs of a session established: verified findings and the sources behind them."""

    findings: list[Finding] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)


class RunStore(Protocol):
    async def start(self) -> None: ...
    async def aclose(self) -> None: ...
    async def create_session(self, title: str) -> SessionRecord: ...
    async def get_session(self, session_id: str) -> SessionRecord | None: ...
    async def list_sessions(self) -> list[SessionRecord]: ...
    async def save_run(self, record: RunRecord) -> None: ...
    async def get_run(self, run_id: str) -> RunRecord | None: ...
    async def list_runs(self, session_id: str | None = None) -> list[RunRecord]: ...
    async def unfinished_runs(self) -> list[RunRecord]: ...
    async def queue_run(
        self, run_id: str, *, resume: dict[str, Any] | None, from_phases: frozenset[RunPhase]
    ) -> RunRecord | None:
        """Atomically move a run in one of `from_phases` back to `queued` for the worker, storing the
        value for its pending interrupt. None if the run was not in one of those phases."""
        ...

    async def clear_resume(self, run_id: str) -> None: ...
    async def request_cancel(self, run_id: str) -> RunRecord | None: ...
    async def cancel_requested_runs(self) -> list[RunRecord]:
        """Runs not yet finished whose cancellation was requested."""
        ...

    async def record_invocation(self, record: ToolInvocationRecord, task_id: str | None) -> None: ...
    async def find_invocations(self, run_id: str, args_hash: str) -> list[ToolInvocationRecord]: ...
    async def invocations(self, run_id: str) -> list[ToolInvocationRecord]: ...
    async def save_approval(self, approval: ApprovalRecord) -> ApprovalRecord: ...
    async def get_approval(self, approval_id: str) -> ApprovalRecord | None: ...
    async def list_approvals(
        self, *, run_id: str | None = None, status: ApprovalStatus | None = None
    ) -> list[ApprovalRecord]: ...
    async def decide_approval(
        self, approval_id: str, status: ApprovalStatus, *, actor: str, reason: str | None
    ) -> ApprovalRecord | None: ...
    async def expire_approvals(self, run_id: str) -> int: ...
    async def append_audit(self, entry: AuditEntry) -> None: ...
    async def audit_entries(self, *, run_id: str | None = None, limit: int = 100) -> list[AuditEntry]: ...
    async def run_stats(self, limit: int = 100) -> list[RunStats]: ...
    async def save_results(self, run_id: str, results: RunResults) -> None: ...
    async def session_findings(self, session_id: str) -> list[Finding]: ...
    async def recall(self, session_id: str, *, exclude_run: str | None = None) -> Recall: ...


def persisted(record: ToolInvocationRecord) -> ToolInvocationRecord:
    """The copy that is stored: argument values under sensitive keys are masked."""
    return record.model_copy(update={"arguments": redact(record.arguments)})


def _recall_from(findings: list[tuple[str, Finding]], sources: dict[str, Source]) -> Recall:
    picked: dict[str, Finding] = {}
    run_ids: list[str] = []
    for run_id, f in findings:
        if f.verified and f.id not in picked:
            picked[f.id] = f
            if run_id not in run_ids:
                run_ids.append(run_id)
    used = {f.source_id for f in picked.values()}
    return Recall(
        findings=list(picked.values()),
        sources=[s for sid, s in sources.items() if sid in used],
        run_ids=run_ids,
    )


class MemoryRunStore:
    def __init__(self) -> None:
        self.sessions: dict[str, SessionRecord] = {}
        self.runs: dict[str, RunRecord] = {}
        self.tool_calls: dict[str, dict[str, tuple[ToolInvocationRecord, str | None]]] = defaultdict(dict)
        self.results: dict[str, RunResults] = {}
        self.approvals: dict[str, ApprovalRecord] = {}
        self.audit: list[AuditEntry] = []

    async def start(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def create_session(self, title: str) -> SessionRecord:
        session = SessionRecord(title=title)
        self.sessions[session.id] = session
        return session

    async def get_session(self, session_id: str) -> SessionRecord | None:
        return self.sessions.get(session_id)

    async def list_sessions(self) -> list[SessionRecord]:
        return sorted(self.sessions.values(), key=lambda s: s.created_at, reverse=True)

    async def save_run(self, record: RunRecord) -> None:
        stored = record.model_copy(deep=True)
        existing = self.runs.get(record.id)
        if existing is not None:  # like Postgres: queue fields have their own methods
            stored.resume, stored.cancel_requested = existing.resume, existing.cancel_requested
        self.runs[record.id] = stored

    async def get_run(self, run_id: str) -> RunRecord | None:
        record = self.runs.get(run_id)
        return record.model_copy(deep=True) if record else None

    async def list_runs(self, session_id: str | None = None) -> list[RunRecord]:
        runs = [r for r in self.runs.values() if session_id is None or r.session_id == session_id]
        return [r.model_copy(deep=True) for r in sorted(runs, key=lambda r: r.created_at, reverse=True)]

    async def unfinished_runs(self) -> list[RunRecord]:
        return [r.model_copy(deep=True) for r in self.runs.values() if r.phase in UNFINISHED_PHASES]

    async def queue_run(
        self, run_id: str, *, resume: dict[str, Any] | None, from_phases: frozenset[RunPhase]
    ) -> RunRecord | None:
        record = self.runs.get(run_id)
        if record is None or record.phase not in from_phases:
            return None
        if record.phase in TERMINAL_PHASES:  # a resumed cancelled run: its old request is done
            record.cancel_requested = False
        record.phase, record.awaiting, record.resume = RunPhase.QUEUED, None, resume
        record.error, record.finished_at = None, None
        return record.model_copy(deep=True)

    async def clear_resume(self, run_id: str) -> None:
        if run_id in self.runs:
            self.runs[run_id].resume = None

    async def request_cancel(self, run_id: str) -> RunRecord | None:
        record = self.runs.get(run_id)
        if record is None or record.phase in TERMINAL_PHASES:
            return None
        record.cancel_requested = True
        return record.model_copy(deep=True)

    async def cancel_requested_runs(self) -> list[RunRecord]:
        return [
            r.model_copy(deep=True)
            for r in self.runs.values()
            if r.cancel_requested and r.phase not in TERMINAL_PHASES
        ]

    async def record_invocation(self, record: ToolInvocationRecord, task_id: str | None) -> None:
        self.tool_calls[record.run_id][record.id] = (persisted(record), task_id)  # upsert by id

    async def find_invocations(self, run_id: str, args_hash: str) -> list[ToolInvocationRecord]:
        return [r for r, _ in self.tool_calls.get(run_id, {}).values() if r.args_hash == args_hash]

    async def invocations(self, run_id: str) -> list[ToolInvocationRecord]:
        return [r for r, _ in self.tool_calls.get(run_id, {}).values()]

    async def save_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        existing = self.approvals.setdefault(approval.id, approval.model_copy(deep=True))
        return existing.model_copy(deep=True)

    async def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        found = self.approvals.get(approval_id)
        return found.model_copy(deep=True) if found else None

    async def list_approvals(
        self, *, run_id: str | None = None, status: ApprovalStatus | None = None
    ) -> list[ApprovalRecord]:
        return [
            a.model_copy(deep=True)
            for a in sorted(self.approvals.values(), key=lambda a: a.created_at)
            if (run_id is None or a.run_id == run_id) and (status is None or a.status is status)
        ]

    async def decide_approval(
        self, approval_id: str, status: ApprovalStatus, *, actor: str, reason: str | None
    ) -> ApprovalRecord | None:
        found = self.approvals.get(approval_id)
        if found is None or found.status is not ApprovalStatus.PENDING:
            return None
        found.status, found.decided_by, found.decision_reason = status, actor, reason
        found.decided_at = datetime.now(UTC)
        return found.model_copy(deep=True)

    async def expire_approvals(self, run_id: str) -> int:
        pending = [
            a for a in self.approvals.values() if a.run_id == run_id and a.status is ApprovalStatus.PENDING
        ]
        for a in pending:
            a.status, a.decided_by, a.decided_at = ApprovalStatus.EXPIRED, "system", datetime.now(UTC)
        return len(pending)

    async def append_audit(self, entry: AuditEntry) -> None:
        self.audit.append(
            entry.model_copy(update={"id": len(self.audit) + 1, "details": redact(entry.details)})
        )

    async def audit_entries(self, *, run_id: str | None = None, limit: int = 100) -> list[AuditEntry]:
        entries = [e for e in self.audit if run_id is None or e.run_id == run_id]
        return list(reversed(entries))[:limit]

    async def run_stats(self, limit: int = 100) -> list[RunStats]:
        out = []
        for record in sorted(self.runs.values(), key=lambda r: r.created_at, reverse=True)[:limit]:
            results = self.results.get(record.id)
            statuses: dict[str, int] = {}
            for r, _ in self.tool_calls.get(record.id, {}).values():
                statuses[r.status.value] = statuses.get(r.status.value, 0) + 1
            out.append(
                RunStats(
                    record=record.model_copy(deep=True),
                    usage=results.usage if results else None,
                    report=results.report.metrics if results and results.report else None,
                    tool_statuses=statuses,
                )
            )
        return out

    async def save_results(self, run_id: str, results: RunResults) -> None:
        self.results[run_id] = results

    def _session_rows(self, session_id: str, exclude_run: str | None = None) -> list[str]:
        return [
            r.id
            for r in sorted(self.runs.values(), key=lambda r: r.created_at)
            if r.session_id == session_id and r.id != exclude_run and r.id in self.results
        ]

    async def session_findings(self, session_id: str) -> list[Finding]:
        found = {f.id: f for rid in self._session_rows(session_id) for f in self.results[rid].findings}
        return list(found.values())

    async def recall(self, session_id: str, *, exclude_run: str | None = None) -> Recall:
        run_ids = [
            rid
            for rid in self._session_rows(session_id, exclude_run)
            if self.runs[rid].phase is RunPhase.COMPLETED
        ]
        findings = [(rid, f) for rid in run_ids for f in self.results[rid].findings]
        sources = {s.id: s for rid in run_ids for s in self.results[rid].sources}
        return _recall_from(findings, sources)


class PostgresRunStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)

    async def start(self) -> None:
        async with self.engine.connect() as conn:  # fail fast if the database is unreachable
            await conn.exec_driver_sql("SELECT 1")

    async def aclose(self) -> None:
        await self.engine.dispose()

    # ---- sessions --------------------------------------------------------------------------------

    async def create_session(self, title: str) -> SessionRecord:
        session = SessionRecord(title=title)
        async with self.sessionmaker.begin() as db:
            db.add(SessionRow(id=session.id, title=session.title, created_at=session.created_at))
        return session

    async def get_session(self, session_id: str) -> SessionRecord | None:
        async with self.sessionmaker() as db:
            row = await db.get(SessionRow, session_id)
        return SessionRecord(id=row.id, title=row.title, created_at=row.created_at) if row else None

    async def list_sessions(self) -> list[SessionRecord]:
        async with self.sessionmaker() as db:
            rows = (await db.scalars(select(SessionRow).order_by(SessionRow.created_at.desc()))).all()
        return [SessionRecord(id=r.id, title=r.title, created_at=r.created_at) for r in rows]

    # ---- runs ------------------------------------------------------------------------------------

    async def save_run(self, record: RunRecord) -> None:
        values = {
            "id": record.id,
            "session_id": record.session_id,
            "parent_run_id": record.parent_run_id,
            "objective": record.objective,
            "profile": record.profile,
            "limits": record.limits.model_dump(mode="json"),
            "phase": record.phase.value,
            "awaiting": record.awaiting,
            "error": record.error,
            "created_at": record.created_at,
            "finished_at": record.finished_at,
        }
        stmt = insert(RunRow).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[RunRow.id],
            set_={k: stmt.excluded[k] for k in ("phase", "awaiting", "error", "finished_at", "session_id")},
        )
        async with self.sessionmaker.begin() as db:
            await db.execute(stmt)

    @staticmethod
    def _record(row: RunRow) -> RunRecord:
        return RunRecord(
            id=row.id,
            objective=row.objective,
            session_id=row.session_id,
            parent_run_id=row.parent_run_id,
            profile=row.profile,
            limits=RunLimits.model_validate(row.limits),
            phase=RunPhase(row.phase),
            awaiting=row.awaiting,
            error=row.error,
            created_at=row.created_at,
            finished_at=row.finished_at,
            resume=row.resume,
            cancel_requested=bool(row.cancel_requested),
        )

    async def get_run(self, run_id: str) -> RunRecord | None:
        async with self.sessionmaker() as db:
            row = await db.get(RunRow, run_id)
        return self._record(row) if row else None

    async def list_runs(self, session_id: str | None = None) -> list[RunRecord]:
        query = select(RunRow).order_by(RunRow.created_at.desc())
        if session_id is not None:
            query = query.where(RunRow.session_id == session_id)
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query)).all()
        return [self._record(r) for r in rows]

    async def unfinished_runs(self) -> list[RunRecord]:
        query = select(RunRow).where(RunRow.phase.in_([p.value for p in UNFINISHED_PHASES]))
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query.order_by(RunRow.created_at))).all()
        return [self._record(r) for r in rows]

    async def queue_run(
        self, run_id: str, *, resume: dict[str, Any] | None, from_phases: frozenset[RunPhase]
    ) -> RunRecord | None:
        stmt = (
            update(RunRow)
            .where(RunRow.id == run_id, RunRow.phase.in_([p.value for p in from_phases]))
            .values(
                phase=RunPhase.QUEUED.value,
                awaiting=None,
                resume=resume,
                error=None,
                finished_at=None,
                # a resumed cancelled run: its old cancel request is done
                cancel_requested=case(
                    (RunRow.phase.in_([p.value for p in TERMINAL_PHASES]), False),
                    else_=RunRow.cancel_requested,
                ),
            )
            .returning(RunRow)
        )
        async with self.sessionmaker.begin() as db:
            row = (await db.execute(stmt)).scalar_one_or_none()
            return self._record(row) if row else None

    async def clear_resume(self, run_id: str) -> None:
        async with self.sessionmaker.begin() as db:
            await db.execute(update(RunRow).where(RunRow.id == run_id).values(resume=None))

    async def request_cancel(self, run_id: str) -> RunRecord | None:
        stmt = (
            update(RunRow)
            .where(RunRow.id == run_id, RunRow.phase.not_in([p.value for p in TERMINAL_PHASES]))
            .values(cancel_requested=True)
            .returning(RunRow)
        )
        async with self.sessionmaker.begin() as db:
            row = (await db.execute(stmt)).scalar_one_or_none()
            return self._record(row) if row else None

    async def cancel_requested_runs(self) -> list[RunRecord]:
        query = select(RunRow).where(
            RunRow.cancel_requested.is_(True), RunRow.phase.not_in([p.value for p in TERMINAL_PHASES])
        )
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query)).all()
        return [self._record(r) for r in rows]

    # ---- tool-invocation journal -----------------------------------------------------------------

    async def record_invocation(self, record: ToolInvocationRecord, task_id: str | None) -> None:
        """Upsert by id: a side-effecting call is written as `started` first, then with its outcome."""
        stored = persisted(record)
        stmt = insert(ToolInvocationRow).values(
            id=stored.id,
            run_id=stored.run_id,
            task_id=task_id,
            tool=stored.tool,
            status=stored.status.value,
            args_hash=stored.args_hash,
            attempts=stored.attempts,
            duration_ms=stored.duration_ms,
            error=stored.error,
            arguments=stored.model_dump(mode="json")["arguments"],
            result_preview=stored.result_preview,
            started_at=stored.started_at,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ToolInvocationRow.id],
            set_={
                k: stmt.excluded[k] for k in ("status", "attempts", "duration_ms", "error", "result_preview")
            },
        )
        async with self.sessionmaker.begin() as db:
            await db.execute(stmt)

    @staticmethod
    def _invocation(r: ToolInvocationRow) -> ToolInvocationRecord:
        return ToolInvocationRecord.model_validate(
            {
                "id": r.id,
                "run_id": r.run_id,
                "tool": r.tool,
                "arguments": r.arguments,
                "args_hash": r.args_hash,
                "permission": None,
                "status": r.status,
                "attempts": r.attempts,
                "duration_ms": r.duration_ms,
                "error": r.error,
                "result_preview": r.result_preview,
                "started_at": r.started_at,
            }
        )

    async def find_invocations(self, run_id: str, args_hash: str) -> list[ToolInvocationRecord]:
        query = (
            select(ToolInvocationRow)
            .where(ToolInvocationRow.run_id == run_id, ToolInvocationRow.args_hash == args_hash)
            .order_by(ToolInvocationRow.started_at)
        )
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query)).all()
        return [self._invocation(r) for r in rows]

    async def invocations(self, run_id: str) -> list[ToolInvocationRecord]:
        query = (
            select(ToolInvocationRow)
            .where(ToolInvocationRow.run_id == run_id)
            .order_by(ToolInvocationRow.started_at)
        )
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query)).all()
        return [self._invocation(r) for r in rows]

    # ---- approvals -------------------------------------------------------------------------------

    @staticmethod
    def _approval(r: ApprovalRow) -> ApprovalRecord:
        return ApprovalRecord(
            id=r.id,
            run_id=r.run_id,
            action_id=r.action_id,
            tool=r.tool,
            permission=r.permission,
            arguments=r.arguments,
            summary=r.summary,
            reason=r.reason,
            status=ApprovalStatus(r.status),
            decided_by=r.decided_by,
            decision_reason=r.decision_reason,
            created_at=r.created_at,
            decided_at=r.decided_at,
        )

    async def save_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        """Idempotent on the id: an existing approval (possibly already decided) is returned unchanged."""
        values = approval.model_dump(mode="python")
        values["status"] = approval.status.value
        async with self.sessionmaker.begin() as db:
            await db.execute(insert(ApprovalRow).values(**values).on_conflict_do_nothing())
            row = await db.get(ApprovalRow, approval.id)
            assert row is not None
            return self._approval(row)

    async def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        async with self.sessionmaker() as db:
            row = await db.get(ApprovalRow, approval_id)
        return self._approval(row) if row else None

    async def list_approvals(
        self, *, run_id: str | None = None, status: ApprovalStatus | None = None
    ) -> list[ApprovalRecord]:
        query = select(ApprovalRow).order_by(ApprovalRow.created_at)
        if run_id is not None:
            query = query.where(ApprovalRow.run_id == run_id)
        if status is not None:
            query = query.where(ApprovalRow.status == status.value)
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query)).all()
        return [self._approval(r) for r in rows]

    async def decide_approval(
        self, approval_id: str, status: ApprovalStatus, *, actor: str, reason: str | None
    ) -> ApprovalRecord | None:
        """Atomic: only a pending approval can be decided, so two concurrent decisions cannot both win."""
        stmt = (
            update(ApprovalRow)
            .where(ApprovalRow.id == approval_id, ApprovalRow.status == ApprovalStatus.PENDING.value)
            .values(
                status=status.value, decided_by=actor, decision_reason=reason, decided_at=datetime.now(UTC)
            )
            .returning(ApprovalRow)
        )
        async with self.sessionmaker.begin() as db:
            row = (await db.scalars(stmt)).one_or_none()
            return self._approval(row) if row else None

    async def expire_approvals(self, run_id: str) -> int:
        stmt = (
            update(ApprovalRow)
            .where(ApprovalRow.run_id == run_id, ApprovalRow.status == ApprovalStatus.PENDING.value)
            .values(status=ApprovalStatus.EXPIRED.value, decided_by="system", decided_at=datetime.now(UTC))
        )
        async with self.sessionmaker.begin() as db:
            result = await db.execute(stmt)
        return int(getattr(result, "rowcount", 0) or 0)

    # ---- audit log -------------------------------------------------------------------------------

    async def append_audit(self, entry: AuditEntry) -> None:
        async with self.sessionmaker.begin() as db:
            db.add(
                AuditRow(
                    ts=entry.ts,
                    actor=entry.actor,
                    event=entry.event,
                    run_id=entry.run_id,
                    details=redact(entry.model_dump(mode="json")["details"]),
                )
            )

    async def audit_entries(self, *, run_id: str | None = None, limit: int = 100) -> list[AuditEntry]:
        query = select(AuditRow).order_by(AuditRow.id.desc()).limit(limit)
        if run_id is not None:
            query = query.where(AuditRow.run_id == run_id)
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query)).all()
        return [
            AuditEntry(id=r.id, ts=r.ts, actor=r.actor, event=r.event, run_id=r.run_id, details=r.details)
            for r in rows
        ]

    # ---- metrics ---------------------------------------------------------------------------------

    async def run_stats(self, limit: int = 100) -> list[RunStats]:
        async with self.sessionmaker() as db:
            runs = (await db.scalars(select(RunRow).order_by(RunRow.created_at.desc()).limit(limit))).all()
            ids = [r.id for r in runs]
            counts = (
                await db.execute(
                    select(ToolInvocationRow.run_id, ToolInvocationRow.status, func.count())
                    .where(ToolInvocationRow.run_id.in_(ids))
                    .group_by(ToolInvocationRow.run_id, ToolInvocationRow.status)
                )
            ).all()
            reports = (
                await db.execute(select(ReportRow.run_id, ReportRow.data).where(ReportRow.run_id.in_(ids)))
            ).all()
        statuses: dict[str, dict[str, int]] = defaultdict(dict)
        for run_id, status, n in counts:
            statuses[run_id][status] = int(n)
        metrics = {
            rid: ReportMetrics.model_validate((data or {}).get("metrics") or {}) for rid, data in reports
        }
        return [
            RunStats(
                record=self._record(r),
                usage=UsageDelta.model_validate(r.usage) if r.usage else None,
                report=metrics.get(r.id),
                tool_statuses=statuses.get(r.id, {}),
            )
            for r in runs
        ]

    # ---- results ---------------------------------------------------------------------------------

    async def save_results(self, run_id: str, results: RunResults) -> None:
        """Idempotent: replaces whatever was saved for the run before."""
        async with self.sessionmaker.begin() as db:
            run = await db.get(RunRow, run_id)
            session_id = run.session_id if run else None
            if run is not None:
                run.usage = results.usage.model_dump(mode="json") if results.usage else None
                run.stop_reason = results.stop_reason
            for table in (PlanTaskRow, SourceRow, FindingRow, ReportRow):
                await db.execute(delete(table).where(table.run_id == run_id))
            db.add_all(
                PlanTaskRow(
                    run_id=run_id,
                    id=t.id,
                    title=t.title,
                    kind=t.kind.value,
                    status=t.status.value,
                    round=t.round,
                    data=t.model_dump(mode="json"),
                )
                for t in results.tasks
            )
            db.add_all(
                SourceRow(
                    run_id=run_id,
                    id=s.id,
                    url=s.url,
                    source_type=s.source_type.value,
                    score=s.score,
                    data=s.model_dump(mode="json"),
                )
                for s in results.sources
            )
            db.add_all(
                FindingRow(
                    run_id=run_id,
                    id=f.id,
                    session_id=session_id,
                    subject=f.subject,
                    attribute=f.attribute,
                    value=f.value,
                    verified=f.verified,
                    source_id=f.source_id,
                    data=f.model_dump(mode="json"),
                )
                for f in results.findings
            )
            if results.report is not None:
                db.add(
                    ReportRow(
                        run_id=run_id,
                        markdown=results.report.markdown,
                        is_partial=results.report.is_partial,
                        data=results.report.model_dump(mode="json"),
                    )
                )

    async def session_findings(self, session_id: str) -> list[Finding]:
        query = (
            select(FindingRow.data)
            .join(RunRow, RunRow.id == FindingRow.run_id)
            .where(FindingRow.session_id == session_id)
            .order_by(RunRow.created_at, FindingRow.subject, FindingRow.attribute)
        )
        async with self.sessionmaker() as db:
            rows = (await db.scalars(query)).all()
        found = {d["id"]: Finding.model_validate(d) for d in rows}
        return list(found.values())

    async def recall(self, session_id: str, *, exclude_run: str | None = None) -> Recall:
        runs = (
            select(RunRow.id)
            .where(RunRow.session_id == session_id, RunRow.phase == RunPhase.COMPLETED.value)
            .where(RunRow.id != (exclude_run or ""))
        )
        async with self.sessionmaker() as db:
            frows = (
                await db.execute(
                    select(FindingRow.run_id, FindingRow.data)
                    .join(RunRow, RunRow.id == FindingRow.run_id)
                    .where(FindingRow.run_id.in_(runs), FindingRow.verified.is_(True))
                    .order_by(RunRow.created_at)
                )
            ).all()
            srows = (await db.scalars(select(SourceRow.data).where(SourceRow.run_id.in_(runs)))).all()
        findings = [(rid, Finding.model_validate(d)) for rid, d in frows]
        sources = {d["id"]: Source.model_validate(d) for d in srows}
        return _recall_from(findings, sources)
