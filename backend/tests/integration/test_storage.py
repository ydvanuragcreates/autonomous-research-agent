"""Storage contracts and crash recovery against real Postgres and Redis."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.execution.events import RedisEventLog
from app.execution.records import RunPhase, RunRecord
from app.execution.run_executor import RunExecutor
from app.orchestration import prompts
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.graph import checkpoint_serde
from app.orchestration.state import Finding, Report, Source, TaskStatus, UsageDelta
from app.persistence.checkpoint import ThreadedPostgresSaver, make_pool
from app.persistence.db import make_engine
from app.persistence.store import PostgresRunStore, RunResults
from app.tools.base import ToolResult
from app.tools.cache import RedisToolCache, ToolResultCache
from app.tools.executor import InvocationStatus, ToolExecutor, ToolInvocationRecord
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistry
from tests.fakes import gateway_with
from tests.graph_fakes import FakeLLM, task_question, web_tools
from tests.unit.test_graph import KNOWN, SUFFICIENT, TWO_PLUS_ANALYZE
from tests.unit.test_persistence import SecondStepGate

pytestmark = pytest.mark.integration


@pytest.fixture
async def store(database_url: str) -> AsyncIterator[PostgresRunStore]:
    pg = PostgresRunStore(make_engine(database_url))
    await pg.start()
    yield pg
    await pg.aclose()


@pytest.fixture
async def saver(database_url: str) -> AsyncIterator[ThreadedPostgresSaver]:
    cp = ThreadedPostgresSaver(make_pool(database_url, max_size=4), serde=checkpoint_serde())
    await cp.asetup()
    yield cp
    await cp.aclose()


def finding(fid: str, *, verified: bool = True, source_id: str = "src_1", subject: str = "Acme") -> Finding:
    return Finding(
        id=fid,
        task_id="r1-t1",
        source_id=source_id,
        url="https://acme.test/pricing",
        subject=subject,
        attribute="pricing",
        value="$10 per month",
        claim="Acme costs $10 per month.",
        quote="Acme pricing is $10 per month.",
        quote_score=100.0,
        quote_verified=verified,
        value_grounded=True,
        subject_grounded=True,
        verified=verified,
    )


def run_record(session_id: str, phase: RunPhase = RunPhase.QUEUED, **extra: Any) -> RunRecord:
    extra.setdefault("limits", RunLimits())
    return RunRecord(id=uuid.uuid4().hex, objective="Compare", session_id=session_id, phase=phase, **extra)


# ---- Postgres run store -------------------------------------------------------------------------


async def test_run_records_round_trip(store: PostgresRunStore) -> None:
    session = await store.create_session("Pricing research")
    assert await store.get_session(session.id) == session
    record = run_record(session.id, limits=RunLimits(max_rounds=2))
    await store.save_run(record)
    record.phase = RunPhase.AWAITING_INPUT
    record.awaiting = {"type": "clarification", "questions": ["Which region?"]}
    await store.save_run(record)

    loaded = await store.get_run(record.id)
    assert loaded is not None
    assert loaded.phase is RunPhase.AWAITING_INPUT and loaded.awaiting == record.awaiting
    assert loaded.limits.max_rounds == 2 and loaded.session_id == session.id
    assert [r.id for r in await store.list_runs(session.id)] == [record.id]
    assert await store.get_run("missing") is None

    running = run_record(session.id, RunPhase.RUNNING)
    await store.save_run(running)
    unfinished = {r.id for r in await store.unfinished_runs()}
    assert running.id in unfinished and record.id not in unfinished


async def test_invocations_and_results(store: PostgresRunStore) -> None:
    session = await store.create_session("s")
    record = run_record(session.id, RunPhase.COMPLETED)
    await store.save_run(record)
    call = ToolInvocationRecord(
        run_id=record.id,
        tool="web__search",
        arguments={"query": "acme pricing"},
        args_hash="h1",
        permission=None,
        status=InvocationStatus.SUCCEEDED,
        attempts=1,
    )
    await store.record_invocation(call, "r1-t1")
    await store.record_invocation(call, "r1-t1")  # idempotent on id
    assert [c.args_hash for c in await store.invocations(record.id)] == ["h1"]

    results = RunResults(
        sources=[Source(id="src_1", url="https://acme.test/pricing", kind="page")],
        findings=[finding("f_1"), finding("f_2", verified=False)],
        report=Report(markdown="# Report"),
        usage=UsageDelta(llm_calls=3, tool_calls=1),
        stop_reason=None,
    )
    await store.save_results(record.id, results)
    await store.save_results(record.id, results)  # replaces, does not duplicate
    assert sorted(f.id for f in await store.session_findings(session.id)) == ["f_1", "f_2"]

    later = run_record(session.id, RunPhase.RUNNING, created_at=datetime.now(UTC) + timedelta(seconds=1))
    await store.save_run(later)
    recall = await store.recall(session.id, exclude_run=later.id)
    assert [f.id for f in recall.findings] == ["f_1"]  # verified only
    assert [s.id for s in recall.sources] == ["src_1"] and recall.run_ids == [record.id]
    assert (await store.recall(session.id, exclude_run=record.id)).findings == []


# ---- Redis --------------------------------------------------------------------------------------


async def test_redis_event_log_sequences_and_resumes(redis_client: Any) -> None:
    log = RedisEventLog(redis_client)
    await log.prepare("run1")
    for i in range(3):
        log.append("run1", "step", {"i": i})
    await log.flush()
    events = await log.read("run1")
    assert [(e.seq, e.data["i"]) for e in events] == [(1, 0), (2, 1), (3, 2)]
    assert [e.seq for e in await log.read("run1", after=2)] == [3]

    restarted = RedisEventLog(redis_client)  # a new process continues the sequence
    await restarted.prepare("run1")
    assert restarted.append("run1", "step", {}).seq == 4
    await restarted.flush()
    assert [e.seq for e in await restarted.read("run1", after=3)] == [4]


async def test_redis_tool_cache(redis_client: Any) -> None:
    cache = RedisToolCache(redis_client, "run1", ttl_s=60)
    assert await cache.get("h") is None
    await cache.put("h", ToolResult(content="hello", structured={"a": 1}))
    hit = await cache.get("h")
    assert hit is not None and hit.content == "hello" and hit.structured == {"a": 1}
    assert 0 < await redis_client.ttl("toolcache:run1:h") <= 60
    assert await RedisToolCache(redis_client, "run2", ttl_s=60).get("h") is None


# ---- end to end ---------------------------------------------------------------------------------


def executor(
    llm: FakeLLM, store: PostgresRunStore, saver: ThreadedPostgresSaver, redis_client: Any
) -> RunExecutor:
    registry = ToolRegistry()
    web_tools(registry)

    def cache(run_id: str) -> ToolResultCache:
        return RedisToolCache(redis_client, run_id, ttl_s=600)

    deps = GraphDeps(
        gateway=gateway_with(llm),  # type: ignore[arg-type]
        registry=registry,
        executor=ToolExecutor(registry, ToolPolicy()),
        cache_factory=cache,
    )
    return RunExecutor(deps, checkpointer=saver, store=store, events=RedisEventLog(redis_client))


async def test_crash_and_resume_across_processes(
    store: PostgresRunStore, saver: ThreadedPostgresSaver, redis_client: Any
) -> None:
    """Phase 5 exit criterion on real storage: kill mid-run -> resume -> no repeated completed tasks
    or tool calls. Process B shares nothing with A but Postgres and Redis."""
    gate = SecondStepGate("Acme")
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], research=gate)
    process_a = executor(llm, store, saver, redis_client)
    record = await process_a.start("Compare", limits=RunLimits(max_parallel_tasks=2))
    await asyncio.wait_for(gate.reached.wait(), timeout=10)

    async def globex_done() -> None:
        while True:
            events = await process_a.events(record.id)
            if any(e.type == "task_completed" and e.data["task_id"] == "r1-t2" for e in events):
                return
            await asyncio.sleep(0.05)

    await asyncio.wait_for(globex_done(), timeout=10)
    await process_a.shutdown()

    def research_calls(topic: str) -> int:
        return sum(1 for r in llm.calls_for(prompts.RESEARCH_SYSTEM) if topic in task_question(r))

    globex_before = research_calls("Globex")
    gate.release.set()
    process_b = executor(llm, store, saver, redis_client)
    assert record.id in await process_b.recover()
    final = await process_b.wait(record.id, timeout=20)

    assert final.phase is RunPhase.COMPLETED
    assert research_calls("Globex") == globex_before
    state = await process_b.state(record.id)
    assert {t.status for t in state["tasks"].values()} == {TaskStatus.DONE}
    calls = await store.invocations(record.id)
    executed = Counter(c.args_hash for c in calls if c.status is InvocationStatus.SUCCEEDED)
    assert executed and max(executed.values()) == 1
    assert [c.tool for c in calls if c.status is InvocationStatus.CACHED] == ["web__search"]
    stored = await store.get_run(record.id)
    assert stored is not None and stored.phase is RunPhase.COMPLETED
    assert len(await store.session_findings(record.session_id or "")) == 4
    await process_b.event_log.flush()
    seqs = [e.seq for e in await process_b.events(record.id)]
    assert seqs == list(range(1, len(seqs) + 1))
    await process_b.shutdown()


# ---- Phase 6: journal, approvals, audit, stats ----------------------------------------------------


async def test_invocation_journal_upserts_and_redacts(store: PostgresRunStore) -> None:
    session = await store.create_session("s")
    record = run_record(session.id, RunPhase.RUNNING)
    await store.save_run(record)
    started = ToolInvocationRecord(
        run_id=record.id,
        tool="mail__send",
        arguments={"to": "x@y.test", "api_key": "sk-secret"},
        args_hash="w1",
        permission=None,
        status=InvocationStatus.STARTED,
    )
    await store.record_invocation(started, "actions")
    done = started.model_copy(update={"status": InvocationStatus.SUCCEEDED, "result_preview": "sent"})
    await store.record_invocation(done, "actions")
    [row] = await store.find_invocations(record.id, "w1")
    assert row.status is InvocationStatus.SUCCEEDED and row.result_preview == "sent"
    assert row.arguments == {"to": "x@y.test", "api_key": "***redacted***"}
    assert await store.find_invocations(record.id, "other") == []


async def test_approvals_are_idempotent_and_decided_once(store: PostgresRunStore) -> None:
    from app.execution.records import ApprovalRecord, ApprovalStatus

    session = await store.create_session("s")
    record = run_record(session.id, RunPhase.AWAITING_INPUT)
    await store.save_run(record)
    approval = ApprovalRecord(
        id="a" * 32,
        run_id=record.id,
        action_id="a1",
        tool="workspace__save_file",
        permission="write",
        arguments={"path": "x.md"},
        summary="save",
        reason="write tool",
    )
    assert (await store.save_approval(approval)).status is ApprovalStatus.PENDING
    decided = await store.decide_approval(approval.id, ApprovalStatus.APPROVED, actor="user", reason="ok")
    assert decided is not None and decided.decided_by == "user" and decided.decided_at is not None
    # Re-raising the same interrupt finds the decided row; a second decision loses.
    assert (await store.save_approval(approval)).status is ApprovalStatus.APPROVED
    assert (
        await store.decide_approval(approval.id, ApprovalStatus.REJECTED, actor="user", reason=None) is None
    )
    second = approval.model_copy(update={"id": "b" * 32, "action_id": "a2"})
    await store.save_approval(second)
    assert [a.id for a in await store.list_approvals(status=ApprovalStatus.PENDING)] == [second.id]
    assert await store.expire_approvals(record.id) == 1
    assert (await store.get_approval(second.id)).status is ApprovalStatus.EXPIRED  # type: ignore[union-attr]


async def test_audit_log_is_append_only(store: PostgresRunStore, database_url: str) -> None:
    import asyncpg

    from app.execution.records import AuditEntry

    await store.append_audit(
        AuditEntry(actor="user", event="run.created", run_id="r1", details={"token": "t"})
    )
    await store.append_audit(AuditEntry(actor="system", event="run.recovered", run_id="r2"))
    entries = await store.audit_entries()
    assert [e.event for e in entries] == ["run.recovered", "run.created"]
    assert entries[1].details == {"token": "***redacted***"}
    assert [e.run_id for e in await store.audit_entries(run_id="r1")] == ["r1"]

    conn = await asyncpg.connect(database_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        for statement in ("UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log"):
            with pytest.raises(asyncpg.RaiseError, match="append-only"):
                await conn.execute(statement)
    finally:
        await conn.close()


async def test_run_stats(store: PostgresRunStore) -> None:
    from app.execution.metrics import run_metrics

    session = await store.create_session("s")
    record = run_record(session.id, RunPhase.COMPLETED, finished_at=datetime.now(UTC))
    await store.save_run(record)
    for status in (
        InvocationStatus.SUCCEEDED,
        InvocationStatus.SUCCEEDED,
        InvocationStatus.FAILED,
        InvocationStatus.CACHED,
    ):
        await store.record_invocation(
            ToolInvocationRecord(
                run_id=record.id,
                tool="web__search",
                arguments={},
                args_hash="h",
                permission=None,
                status=status,
            ),
            None,
        )
    report = Report(markdown="# R")
    report.metrics.verification_rate = 0.5
    await store.save_results(
        record.id, RunResults(report=report, usage=UsageDelta(llm_calls=3, cost_usd=0.01))
    )
    [stats] = await store.run_stats()
    metrics = run_metrics(stats)
    assert metrics.llm_calls == 3 and metrics.cost_usd == 0.01
    assert metrics.tool_calls == 3 and metrics.tool_success_rate == round(2 / 3, 3)
    assert metrics.duplicate_rate == 0.25 and metrics.verification_rate == 0.5


# ---- Phase 7: api/worker split ------------------------------------------------------------------


async def test_two_processes_share_one_event_sequence(redis_client: Any) -> None:
    """The api and the worker both append to a run's stream; Redis assigns the sequence."""
    api, worker = RedisEventLog(redis_client), RedisEventLog(redis_client)
    await api.prepare("run1")
    await worker.prepare("run1")
    api.append("run1", "run_queued", {})
    await api.flush()
    for i in range(3):
        worker.append("run1", "step", {"i": i})
    api.append("run1", "approval_resolved", {})  # api's local estimate is stale (1): Redis says 5
    await worker.flush()
    await api.flush()
    events = await api.read("run1")
    assert [e.seq for e in events] == [1, 2, 3, 4, 5]
    assert events[0].type == "run_queued" and len({e.type for e in events}) == 3


async def test_queue_fields_survive_a_stale_save(store: PostgresRunStore) -> None:
    session = await store.create_session("s")
    record = run_record(session.id, RunPhase.AWAITING_INPUT, awaiting={"type": "approval"})
    await store.save_run(record)
    queued = await store.queue_run(
        record.id, resume={"value": 1}, from_phases=frozenset({RunPhase.AWAITING_INPUT})
    )
    assert queued is not None and queued.phase is RunPhase.QUEUED and queued.awaiting is None
    assert (
        await store.queue_run(record.id, resume=None, from_phases=frozenset({RunPhase.AWAITING_INPUT}))
        is None
    )
    assert (await store.request_cancel(record.id)) is not None
    await store.save_run(record)  # a stale copy (resume None, no cancel) must not erase either
    stored = await store.get_run(record.id)
    assert stored is not None and stored.resume == {"value": 1} and stored.cancel_requested
    assert [r.id for r in await store.cancel_requested_runs()] == [record.id]
    await store.clear_resume(record.id)
    record.phase = RunPhase.CANCELLED
    await store.save_run(record)
    assert await store.cancel_requested_runs() == []
    assert await store.request_cancel(record.id) is None  # finished runs cannot be cancelled
    again = await store.queue_run(record.id, resume=None, from_phases=frozenset({RunPhase.CANCELLED}))
    assert again is not None and not again.cancel_requested and again.resume is None


async def test_api_and_worker_processes_on_real_storage(
    store: PostgresRunStore, saver: ThreadedPostgresSaver, redis_client: Any
) -> None:
    from app.execution.dispatch import RedisDoorbell

    def process(role: str) -> RunExecutor:
        registry = ToolRegistry()
        web_tools(registry)
        deps = GraphDeps(
            gateway=gateway_with(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT])),  # type: ignore[arg-type]
            registry=registry,
            executor=ToolExecutor(registry, ToolPolicy()),
        )
        return RunExecutor(
            deps,
            checkpointer=saver,
            store=store,
            events=RedisEventLog(redis_client),
            role=role,  # type: ignore[arg-type]
            doorbell=RedisDoorbell(redis_client),
        )

    api, worker = process("api"), process("worker")
    stop = asyncio.Event()
    serving = asyncio.create_task(worker.serve(stop, poll_s=30))
    try:
        record = await api.start("Compare Acme and Globex")
        final = await api.wait(record.id, timeout=20)  # woken by the doorbell, not the 30 s poll
        assert final.phase is RunPhase.COMPLETED
        await worker.event_log.flush()
        events = await api.events(record.id)
        assert [e.seq for e in events] == list(range(1, len(events) + 1))
        assert events[0].type == "run_queued"
        assert (await api.state(record.id))["report"] is not None
    finally:
        stop.set()
        await serving
        await worker.shutdown()


async def test_redis_doorbell_waits_past_the_socket_timeout(redis_client: Any) -> None:
    """redis-py's default socket timeout is 5 s; a 7 s wait must neither fail nor return early."""
    import time

    from app.execution.dispatch import RedisDoorbell

    bell = RedisDoorbell(redis_client)
    started = time.monotonic()
    await bell.wait(7)
    assert 6 <= time.monotonic() - started < 9
    waiter = asyncio.create_task(bell.wait(30))
    await asyncio.sleep(0.2)
    await bell.ring()
    await asyncio.wait_for(waiter, timeout=4)  # a ring ends the wait within one slice
