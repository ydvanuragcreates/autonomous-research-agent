"""Run executor (ADR-0006, ADR-0011).

Runs research workflows as supervised asyncio tasks, records their events, handles clarification and
approval resumes and cancellation, resumes interrupted runs from their last checkpoint without
repeating completed tasks, and writes the audit log (who started, approved, cancelled what).

Storage is behind interfaces: the run store (records, audit, results), the event log and the LangGraph
checkpointer. With the in-memory implementations everything is lost on restart; with Postgres and Redis,
`recover()` at startup resumes every run a previous process left queued or running.

Roles (ADR-0013):
- `inline`: this process accepts commands and executes runs (tests, CLI, single-process development).
- `api`: accepts commands but executes nothing. It writes them into the run row (`queue_run`,
  `request_cancel`) and rings the doorbell; reads come from the store, never from a local cache.
- `worker`: executes. `serve()` picks up queued runs, orphaned running runs and cancel requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.core.logging import get_logger
from app.core.tracing import run_tracing
from app.execution.dispatch import Doorbell, MemoryDoorbell
from app.execution.events import EventLog, MemoryEventLog, RunEvent
from app.execution.records import (
    TERMINAL_PHASES,
    ApprovalRecord,
    ApprovalStatus,
    AuditEntry,
    RunPhase,
    RunRecord,
    SessionRecord,
)
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.graph import build_research_graph, checkpoint_serde, initial_state, run_config
from app.persistence.store import MemoryRunStore, RunResults, RunStore

__all__ = [
    "TERMINAL_PHASES",
    "ApprovalNotFoundError",
    "RunEvent",
    "RunExecutor",
    "RunNotFoundError",
    "RunPhase",
    "RunRecord",
    "RunStateError",
    "SessionNotFoundError",
]

log = get_logger(__name__)

SESSION_TITLE_MAX = 120
RunRole = Literal["inline", "api", "worker"]
WAIT_POLL_S = 0.2


class RunNotFoundError(KeyError):
    pass


class SessionNotFoundError(KeyError):
    pass


class RunStateError(RuntimeError):
    pass


class ApprovalNotFoundError(KeyError):
    pass


class RunExecutor:
    def __init__(
        self,
        deps: GraphDeps,
        *,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        store: RunStore | None = None,
        events: EventLog | None = None,
        max_concurrent_runs: int = 2,
        role: RunRole = "inline",
        doorbell: Doorbell | None = None,
    ) -> None:
        self.role: RunRole = role
        self.doorbell: Doorbell = doorbell or MemoryDoorbell()
        self.store: RunStore = store or MemoryRunStore()
        self.event_log: EventLog = events or MemoryEventLog()
        deps.emit = self._record_event
        deps.audit = self.audit
        if deps.recall is None:
            deps.recall = lambda session_id, run_id: self.store.recall(session_id, exclude_run=run_id)
        if deps.executor.journal is None:
            deps.executor.journal = self.store
        self.deps = deps
        self.graph = build_research_graph(
            deps, checkpointer=checkpointer or InMemorySaver(serde=checkpoint_serde())
        )
        self._semaphore = asyncio.Semaphore(max_concurrent_runs)
        self._runs: dict[str, RunRecord] = {}  # records of runs touched by this process
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._shutting_down = False
        self._decisions = asyncio.Lock()

    # ---- sessions --------------------------------------------------------------------------------

    async def create_session(self, title: str) -> SessionRecord:
        return await self.store.create_session(title.strip()[:SESSION_TITLE_MAX] or "Untitled")

    async def get_session(self, session_id: str) -> SessionRecord:
        session = await self.store.get_session(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        return session

    # ---- commands --------------------------------------------------------------------------------

    async def start(
        self,
        objective: str,
        *,
        limits: RunLimits | None = None,
        profile: str | None = None,
        session_id: str | None = None,
        parent_run_id: str | None = None,
    ) -> RunRecord:
        if session_id is None:
            session_id = (await self.create_session(objective)).id
        else:
            await self.get_session(session_id)
        if parent_run_id is not None:
            parent = await self.get(parent_run_id)
            if parent.session_id != session_id:
                raise RunStateError(f"Run {parent_run_id} belongs to another session")
        record = RunRecord(
            id=uuid.uuid4().hex,
            objective=objective,
            session_id=session_id,
            parent_run_id=parent_run_id,
            profile=profile,
            limits=limits or RunLimits(),
        )
        self._runs[record.id] = record
        await self.store.save_run(record)
        self._record_event(record.id, "run_queued", {"objective": objective[:500], "session_id": session_id})
        await self.audit("user", "run.created", record.id, {"session_id": session_id, "profile": profile})
        if self.role == "api":
            self._runs.pop(record.id, None)
            await self.doorbell.ring()
        else:
            self._launch(record, self._initial(record))
        return record

    async def answer_clarification(self, run_id: str, answer: str) -> RunRecord:
        record = await self.get(run_id)
        if (
            record.phase is not RunPhase.AWAITING_INPUT
            or (record.awaiting or {}).get("type") != "clarification"
        ):
            raise RunStateError(
                f"Run {run_id} is not waiting for a clarification (phase: {record.phase.value})"
            )
        if self.role == "api":
            record = await self._enqueue(record, answer, {RunPhase.AWAITING_INPUT})
        else:
            record.awaiting = None
            await self.store.save_run(record)
        self._record_event(run_id, "clarification_answered", {})
        await self.audit("user", "clarification.answered", run_id, {})
        if self.role == "api":
            await self.doorbell.ring()
        else:
            self._launch(record, Command(resume=answer))
        return record

    async def resume_interrupted(self, run_id: str) -> RunRecord:
        """Continue a run whose task died (e.g. process restart) from its last checkpoint."""
        record = await self.get(run_id)
        if self.role == "api":
            # The worker resumes queued and orphaned running runs by itself; only a cancelled run
            # needs asking.
            record = await self._enqueue(record, None, {RunPhase.CANCELLED})
            self._record_event(run_id, "run_resumed", {})
            await self.doorbell.ring()
            return record
        if record.phase in TERMINAL_PHASES - {RunPhase.CANCELLED} or self._is_active(run_id):
            raise RunStateError(f"Run {run_id} cannot be resumed (phase: {record.phase.value})")
        self._record_event(run_id, "run_resumed", {})
        self._launch(record, await self._resume_payload(record))
        return record

    async def recover(self) -> list[str]:
        """Resume every run a previous process left queued or running. Returns their ids.
        Inline role only: an api executes nothing, and a worker does this in `serve()`."""
        if self.role != "inline":
            return []
        resumed = []
        for stored in await self.store.unfinished_runs():
            if self._is_active(stored.id):
                continue
            record = await self._load(stored)
            self._record_event(record.id, "run_recovered", {"phase": record.phase.value})
            await self.audit("system", "run.recovered", record.id, {"phase": record.phase.value})
            self._launch(record, await self._resume_payload(record))
            resumed.append(record.id)
        if resumed:
            log.info("runs.recovered", count=len(resumed))
        return resumed

    async def cancel(self, run_id: str) -> RunRecord:
        record = await self.get(run_id)
        if record.phase not in TERMINAL_PHASES:
            await self.audit("user", "run.cancelled", run_id, {"phase": record.phase.value})
        if self.role == "api":
            requested = await self.store.request_cancel(run_id)
            if requested is not None:
                self._record_event(run_id, "cancel_requested", {})
                await self.doorbell.ring()
            return requested or await self.get(run_id)
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        elif record.phase not in TERMINAL_PHASES:
            await self._finish(record, RunPhase.CANCELLED)
        return record

    # ---- approvals -------------------------------------------------------------------------------

    async def get_approval(self, approval_id: str) -> ApprovalRecord:
        approval = await self.store.get_approval(approval_id)
        if approval is None:
            raise ApprovalNotFoundError(approval_id)
        return approval

    async def decide_approval(
        self, approval_id: str, *, approve: bool, reason: str | None = None, actor: str = "user"
    ) -> ApprovalRecord:
        """Record a human decision. When the run's last pending approval is decided, the run resumes and
        executes exactly the approved calls."""
        async with self._decisions:
            approval = await self.get_approval(approval_id)
            if approval.status is not ApprovalStatus.PENDING:
                raise RunStateError(f"Approval {approval_id} is already {approval.status.value}")
            record = await self.get(approval.run_id)
            awaiting = record.awaiting or {}
            listed = {a["id"] for a in awaiting.get("approvals", [])}
            if record.phase is not RunPhase.AWAITING_INPUT or approval_id not in listed:
                raise RunStateError(f"Run {record.id} is not waiting for approval {approval_id}")
            status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            decided = await self.store.decide_approval(approval_id, status, actor=actor, reason=reason)
            if decided is None:
                raise RunStateError(f"Approval {approval_id} was decided concurrently")
            self._record_event(
                record.id,
                "approval_resolved",
                {"approval_id": approval_id, "decision": status.value, "tool": approval.tool},
            )
            await self.audit(
                actor,
                "approval.decided",
                record.id,
                {
                    "approval_id": approval_id,
                    "tool": approval.tool,
                    "decision": status.value,
                    "reason": reason,
                },
            )
            approvals = {a.id: a for a in await self.store.list_approvals(run_id=record.id)}
            if any(approvals[i].status is ApprovalStatus.PENDING for i in listed if i in approvals):
                return decided
            resume = {
                i: {
                    "decision": "approve" if approvals[i].status is ApprovalStatus.APPROVED else "reject",
                    "reason": approvals[i].decision_reason,
                }
                for i in listed
                if i in approvals
            }
            # Wrapped: LangGraph reads a dict whose keys look like hex digests (our approval ids do) as a
            # map of interrupt ids, and would not deliver it to the node.
            value = {"decisions": resume}
            if self.role == "api":
                try:
                    await self._enqueue(record, value, {RunPhase.AWAITING_INPUT})
                except RunStateError:
                    log.warning("approval.resume_not_queued", run_id=record.id)
                    return decided
                await self.doorbell.ring()
                return decided
            record.awaiting = None
            await self.store.save_run(record)
            self._launch(record, Command(resume=value))
            return decided

    async def audit(self, actor: str, event: str, run_id: str | None, details: dict[str, Any]) -> None:
        """Append to the audit log. A failure is logged, never raised: auditing must not break a run."""
        try:
            await self.store.append_audit(
                AuditEntry(actor=actor, event=event, run_id=run_id, details=details)
            )
        except Exception:
            log.exception("audit.write_failed", event_name=event)

    async def wait(self, run_id: str, timeout: float | None = None) -> RunRecord:  # noqa: ASYNC109
        if self.role == "api":  # the run executes elsewhere: poll the store
            async with asyncio.timeout(timeout):
                while True:
                    record = await self.get(run_id)
                    if record.phase not in {RunPhase.QUEUED, RunPhase.RUNNING}:
                        return record
                    await asyncio.sleep(WAIT_POLL_S)
        task = self._tasks.get(run_id)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        return await self.get(run_id)

    async def shutdown(self) -> None:
        """Stop active runs without marking them cancelled: they stay `running` in the store, so the
        next process resumes them from their checkpoints."""
        self._shutting_down = True
        tasks = [t for t in self._tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.event_log.flush()

    # ---- queries ---------------------------------------------------------------------------------

    async def get(self, run_id: str) -> RunRecord:
        record = self._runs.get(run_id) if self.role != "api" else None
        if record is not None:
            return record
        stored = await self.store.get_run(run_id)
        if stored is None:
            raise RunNotFoundError(run_id)
        return await self._load(stored)

    async def all_runs(self, session_id: str | None = None) -> list[RunRecord]:
        stored = await self.store.list_runs(session_id)
        if self.role == "api":
            return stored
        return [self._runs.get(r.id, r) for r in stored]

    async def events(self, run_id: str, after: int = 0) -> list[RunEvent]:
        await self.get(run_id)
        return await self.event_log.read(run_id, after)

    async def state(self, run_id: str) -> dict[str, Any]:
        record = await self.get(run_id)
        snapshot = await self.graph.aget_state(run_config(run_id, record.limits))
        return dict(snapshot.values or {})

    # ---- internals -------------------------------------------------------------------------------

    def _initial(self, record: RunRecord) -> dict[str, Any]:
        return initial_state(
            record.objective,
            limits=record.limits,
            profile=record.profile,
            run_id=record.id,
            session_id=record.session_id,
        )

    async def _load(self, stored: RunRecord) -> RunRecord:
        if self.role == "api":  # never cache: the worker changes runs behind this process's back
            await self.event_log.prepare(stored.id)
            return stored
        record = self._runs.setdefault(stored.id, stored)
        await self.event_log.prepare(record.id)
        return record

    async def _enqueue(self, record: RunRecord, value: Any, from_phases: set[RunPhase]) -> RunRecord:
        """Api role: hand a command to the worker through the run row. The resume value is tagged with
        the interrupt it answers, so it can never be applied to a later interrupt."""
        resume = None
        if value is not None:
            resume = {"value": value, "interrupt_id": (record.awaiting or {}).get("interrupt_id")}
        queued = await self.store.queue_run(record.id, resume=resume, from_phases=frozenset(from_phases))
        if queued is None:
            raise RunStateError(f"Run {record.id} changed concurrently; reload it")
        return queued

    # ---- worker ----------------------------------------------------------------------------------

    async def serve(self, stop: asyncio.Event, *, poll_s: float = 5.0) -> None:
        """Worker loop: dispatch pending work, then sleep until rung, polled or stopped."""
        log.info("worker.serving", poll_s=poll_s)
        while not stop.is_set():
            try:
                await self.dispatch_pending()
            except Exception:
                log.exception("worker.dispatch_failed")
            waiters = [
                asyncio.create_task(self.doorbell.wait(poll_s)),
                asyncio.create_task(stop.wait()),
            ]
            _, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            for waiter in pending:
                waiter.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def dispatch_pending(self) -> list[str]:
        """One worker pass: carry out cancel requests, then launch every queued run and every running
        run no task of this process drives (a previous worker died). Returns the launched run ids.

        Assumes a single worker process: runs are not leased, so two workers would both launch them."""
        for stored in await self.store.cancel_requested_runs():
            task = self._tasks.get(stored.id)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            else:
                await self._finish(await self._fresh(stored), RunPhase.CANCELLED)
        launched = []
        for stored in await self.store.unfinished_runs():
            if self._is_active(stored.id) or stored.cancel_requested:
                continue
            record = await self._fresh(stored)
            if stored.phase is RunPhase.RUNNING:
                self._record_event(record.id, "run_recovered", {"phase": record.phase.value})
                await self.audit("system", "run.recovered", record.id, {"phase": record.phase.value})
            self._launch(record, await self._worker_payload(record))
            launched.append(record.id)
        return launched

    async def _fresh(self, stored: RunRecord) -> RunRecord:
        """The worker's copy of a run is replaced by the store's whenever it picks the run up."""
        self._runs[stored.id] = stored
        await self.event_log.prepare(stored.id)
        return stored

    async def _worker_payload(self, record: RunRecord) -> Any:
        """Start a new run, answer its pending interrupt with the stored value, or continue it."""
        snapshot = await self.graph.aget_state(run_config(record.id, record.limits))
        if not snapshot.values:
            return self._initial(record)
        pending = snapshot.interrupts
        if pending and record.resume is not None:
            if record.resume.get("interrupt_id") in (None, pending[0].id):
                return Command(resume=record.resume.get("value"))
            log.warning("worker.stale_resume_ignored", run_id=record.id)
        return None

    async def _resume_payload(self, record: RunRecord) -> Any:
        """None continues from the checkpoint; a run that died before its first checkpoint starts over."""
        snapshot = await self.graph.aget_state(run_config(record.id, record.limits))
        return None if snapshot.values else self._initial(record)

    def _is_active(self, run_id: str) -> bool:
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    def _launch(self, record: RunRecord, payload: Any) -> None:
        if self._is_active(record.id):
            raise RunStateError(f"Run {record.id} is already running")
        task = asyncio.create_task(self._drive(record, payload), name=f"run:{record.id}")
        self._tasks[record.id] = task

    async def _drive(self, record: RunRecord, payload: Any) -> None:
        try:
            async with self._semaphore:
                record.phase = RunPhase.RUNNING
                record.error = None
                await self.store.save_run(record)
                self._record_event(record.id, "run_status", {"phase": record.phase.value})
                # "sync": each step's checkpoint and finished tasks' writes are stored before the
                # run moves on, so a hard kill loses at most the in-flight work.
                with run_tracing(run_id=record.id, session_id=record.session_id, profile=record.profile):
                    result = await self.graph.ainvoke(
                        payload, run_config(record.id, record.limits), durability="sync"
                    )
            interrupts = result.get("__interrupt__") if isinstance(result, dict) else None
            await self._clear_resume(record)
            if interrupts:
                record.phase = RunPhase.AWAITING_INPUT
                value = interrupts[0].value
                record.awaiting = (
                    {**value, "interrupt_id": interrupts[0].id} if isinstance(value, dict) else value
                )
                if (record.awaiting or {}).get("type") == "approval":
                    await self._request_approvals(record)
                await self.store.save_run(record)
                self._record_event(
                    record.id, "run_status", {"phase": record.phase.value, "awaiting": record.awaiting}
                )
            else:
                await self._finish(record, RunPhase.COMPLETED)
        except asyncio.CancelledError:
            if self._shutting_down:
                self._record_event(record.id, "run_suspended", {"reason": "process shutting down"})
            else:
                await asyncio.shield(self._finish(record, RunPhase.CANCELLED))
            raise
        except Exception as exc:
            log.exception("run.failed", run_id=record.id)
            record.error = f"{type(exc).__name__}: {exc}"[:500]
            await self._finish(record, RunPhase.FAILED)
        finally:
            if record.phase in TERMINAL_PHASES:
                self.deps.release(record.id)

    async def _clear_resume(self, record: RunRecord) -> None:
        """The stored resume value has been delivered (the graph ran past its interrupt)."""
        if record.resume is not None:
            record.resume = None
            await self.store.clear_resume(record.id)

    async def _request_approvals(self, record: RunRecord) -> None:
        """Create the approval rows for an approval interrupt. Idempotent: the ids are derived from the
        run, the action and its arguments, so a re-raised interrupt finds the existing rows."""
        for item in (record.awaiting or {}).get("approvals", []):
            approval = await self.store.save_approval(
                ApprovalRecord(
                    id=item["id"],
                    run_id=record.id,
                    action_id=item["action_id"],
                    tool=item["tool"],
                    permission=item["permission"],
                    arguments=item["arguments"],
                    summary=item["summary"],
                    reason=item["reason"],
                )
            )
            if approval.status is ApprovalStatus.PENDING:
                self._record_event(
                    record.id,
                    "approval_requested",
                    {"approval_id": approval.id, "tool": approval.tool, "summary": approval.summary},
                )
                await self.audit(
                    "agent",
                    "approval.requested",
                    record.id,
                    {"approval_id": approval.id, "tool": approval.tool, "arguments": approval.arguments},
                )

    async def _finish(self, record: RunRecord, phase: RunPhase) -> None:
        record.phase = phase
        record.finished_at = datetime.now(UTC)
        record.awaiting = None
        try:
            if await self.store.expire_approvals(record.id):
                await self.audit("system", "approval.expired", record.id, {"phase": phase.value})
        except Exception:
            log.exception("run.expire_approvals_failed", run_id=record.id)
        try:
            await self._save_results(record)
        except Exception:
            log.exception("run.save_results_failed", run_id=record.id)
        await self.store.save_run(record)
        self._record_event(record.id, "run_status", {"phase": phase.value, "error": record.error})

    async def _save_results(self, record: RunRecord) -> None:
        state = await self.state(record.id)
        if not state:
            return
        # Recalled findings are saved again under this run: its report relied on them. Session-level
        # reads de-duplicate by finding id.
        await self.store.save_results(
            record.id,
            RunResults(
                tasks=list(state.get("tasks", {}).values()),
                sources=list(state.get("sources", {}).values()),
                findings=list(state.get("findings", {}).values()),
                report=state.get("report"),
                usage=state.get("usage"),
                stop_reason=state.get("stop_reason"),
            ),
        )

    def _record_event(self, run_id: str, event_type: str, data: dict[str, Any]) -> None:
        self.event_log.append(run_id, event_type, data)
