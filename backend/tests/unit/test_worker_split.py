"""Phase 7: the api/worker split. The api executes nothing; the worker picks up what the api queued.

Both executors share only what two containers would share: the run store, the checkpointer, the event
log and the doorbell (in memory here; Postgres and Redis in tests/integration).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from app.execution.dispatch import MemoryDoorbell
from app.execution.records import ApprovalStatus, RunPhase
from app.execution.run_executor import RunExecutor, RunStateError
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.state import TaskSpec
from app.tools.executor import ToolExecutor
from app.tools.policy import ToolPolicy
from tests.fakes import gateway_with
from tests.graph_fakes import FakeLLM
from tests.unit.test_actions import SAVE_SPEC, Setup, save_report
from tests.unit.test_graph import KNOWN, SUFFICIENT, TWO_PLUS_ANALYZE
from tests.unit.test_runs import Gate


class Split(Setup):
    def __init__(self, llm: FakeLLM, workspace: Path) -> None:
        super().__init__(llm, workspace)
        self.doorbell = MemoryDoorbell()

    def make(self, role: str) -> RunExecutor:
        deps = GraphDeps(
            gateway=gateway_with(self.llm),  # type: ignore[arg-type]
            registry=self.registry,
            executor=ToolExecutor(self.registry, ToolPolicy()),
        )
        return RunExecutor(
            deps,
            checkpointer=self.saver,
            store=self.store,
            events=self.events,
            role=role,  # type: ignore[arg-type]
            doorbell=self.doorbell,
        )


class Worker:
    """A worker executor serving in the background, like the worker container."""

    def __init__(self, split: Split) -> None:
        self.runs = split.make("worker")
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(self.runs.serve(self.stop, poll_s=30))

    async def close(self, *, suspend: bool = False) -> None:
        self.stop.set()
        await self.task
        if suspend:
            await self.runs.shutdown()


@pytest.fixture
async def split(tmp_path: Path) -> AsyncIterator[Split]:
    llm = FakeLLM(spec=SAVE_SPEC, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], actions=save_report)
    yield Split(llm, tmp_path)


async def test_api_queues_and_the_worker_executes(split: Split) -> None:
    split.llm.specs = [KNOWN]
    api = split.make("api")
    worker = Worker(split)
    try:
        record = await api.start("Compare Acme and Globex")
        assert record.phase is RunPhase.QUEUED
        assert not api._tasks  # the api never executes
        final = await api.wait(record.id, timeout=10)
        assert final.phase is RunPhase.COMPLETED
        events = await api.events(record.id)
        assert [e.seq for e in events] == list(range(1, len(events) + 1))
        assert events[0].type == "run_queued" and events[-1].data["phase"] == "completed"
        detail = await api.state(record.id)  # read through the shared checkpointer
        assert detail["report"].markdown.startswith("# Compare Acme and Globex")
    finally:
        await worker.close()


async def test_approval_decided_on_the_api_resumes_the_run_on_the_worker(
    split: Split, tmp_path: Path
) -> None:
    api = split.make("api")
    worker = Worker(split)
    try:
        record = await api.wait((await api.start("Compare and save")).id, timeout=10)
        assert record.phase is RunPhase.AWAITING_INPUT and record.awaiting is not None
        assert record.awaiting["type"] == "approval" and record.awaiting["interrupt_id"]
        [approval] = await split.store.list_approvals(run_id=record.id)
        await api.decide_approval(approval.id, approve=True)
        with pytest.raises(RunStateError):  # one decision only
            await api.decide_approval(approval.id, approve=False)
        final = await api.wait(record.id, timeout=10)
        assert final.phase is RunPhase.COMPLETED
        assert (tmp_path / "reports" / "acme-globex.md").exists()
        saves = [c for c in await split.store.invocations(record.id) if c.tool == "workspace__save_file"]
        assert len(saves) == 1
        assert (await split.store.get_run(record.id)).resume is None  # type: ignore[union-attr]
        types = [e.type for e in await api.events(record.id)]
        assert "approval_requested" in types and "approval_resolved" in types
        assert "action_executed" in types
    finally:
        await worker.close()


async def test_clarification_answered_on_the_api(split: Split) -> None:
    asks = TaskSpec(goal="g", needs_clarification=True, clarification_questions=["Which region?"])
    split.llm.specs = [asks, KNOWN]
    api = split.make("api")
    worker = Worker(split)
    try:
        start = await api.start("Research CRMs", limits=RunLimits(allow_clarification=True))
        record = await api.wait(start.id, timeout=10)
        assert record.phase is RunPhase.AWAITING_INPUT
        queued = await api.answer_clarification(record.id, "Europe")
        assert queued.phase is RunPhase.QUEUED and queued.awaiting is None
        assert (await api.wait(record.id, timeout=10)).phase is RunPhase.COMPLETED
        with pytest.raises(RunStateError):
            await api.answer_clarification(record.id, "again")
    finally:
        await worker.close()


async def test_cancel_requested_on_the_api_stops_a_running_run(split: Split) -> None:
    gate = Gate("Acme")
    split.llm.specs = [KNOWN]
    split.llm.research = gate
    api = split.make("api")
    worker = Worker(split)
    try:
        record = await api.start("Compare")
        await asyncio.wait_for(gate.reached.wait(), timeout=5)
        await api.cancel(record.id)
        assert (await api.wait(record.id, timeout=5)).phase is RunPhase.CANCELLED
        assert "cancel_requested" in [e.type for e in await api.events(record.id)]
    finally:
        await worker.close()


async def test_cancel_while_waiting_for_approval_expires_it(split: Split) -> None:
    api = split.make("api")
    worker = Worker(split)
    try:
        record = await api.wait((await api.start("Compare and save")).id, timeout=10)
        assert record.phase is RunPhase.AWAITING_INPUT
        await api.cancel(record.id)
        for _ in range(100):
            if (await api.get(record.id)).phase is RunPhase.CANCELLED:
                break
            await asyncio.sleep(0.02)
        assert (await api.get(record.id)).phase is RunPhase.CANCELLED
        [approval] = await split.store.list_approvals(run_id=record.id)
        assert approval.status is ApprovalStatus.EXPIRED
        # A cancelled run can be resumed; its old cancel request does not stop it again.
        resumed = await api.resume_interrupted(record.id)
        assert resumed.phase is RunPhase.QUEUED and not resumed.cancel_requested
        assert (await api.wait(record.id, timeout=10)).phase is RunPhase.AWAITING_INPUT
    finally:
        await worker.close()


async def test_a_new_worker_resumes_runs_a_previous_worker_left_running(split: Split) -> None:
    gate = Gate("Acme")
    split.llm.specs = [KNOWN]
    split.llm.research = gate
    api = split.make("api")
    first = Worker(split)
    record = await api.start("Compare", limits=RunLimits(max_parallel_tasks=2))
    await asyncio.wait_for(gate.reached.wait(), timeout=5)
    await first.close(suspend=True)  # the worker container stops mid-run
    assert (await api.get(record.id)).phase is RunPhase.RUNNING

    gate.release.set()
    second = Worker(split)
    try:
        assert (await api.wait(record.id, timeout=10)).phase is RunPhase.COMPLETED
        types = [e.type for e in await api.events(record.id)]
        assert "run_suspended" in types and "run_recovered" in types
    finally:
        await second.close()


async def test_a_resume_for_another_interrupt_is_not_applied(split: Split) -> None:
    api = split.make("api")
    worker = Worker(split)
    try:
        record = await api.wait((await api.start("Compare and save")).id, timeout=10)
        await worker.close()  # nothing picks the run up while we tamper with it
        await split.store.queue_run(
            record.id,
            resume={"value": {"decisions": {}}, "interrupt_id": "not-this-one"},
            from_phases=frozenset({RunPhase.AWAITING_INPUT}),
        )
        worker = Worker(split)
        # The stale value is ignored: the run raises its approval interrupt again and waits.
        again = await api.wait(record.id, timeout=10)
        assert again.phase is RunPhase.AWAITING_INPUT
        [approval] = await split.store.list_approvals(run_id=record.id)
        assert approval.status is ApprovalStatus.PENDING
        assert not (split.canary.calls)
    finally:
        await worker.close()


async def test_doorbell_wakes_the_worker_before_its_poll() -> None:
    bell = MemoryDoorbell()
    waiter = asyncio.create_task(bell.wait(30))
    await asyncio.sleep(0)
    await bell.ring()
    await asyncio.wait_for(waiter, timeout=1)
