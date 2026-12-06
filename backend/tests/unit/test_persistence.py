"""Phase 5 behaviour on the in-memory backends: sessions and follow-up runs, recovery across executor
instances, the tool-result cache, the invocation audit, the event log and the SSE stream.

tests/integration/test_storage.py runs the same storage contracts against Postgres and Redis.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import SecretStr

from app.core.config import Settings
from app.core.container import build_container
from app.execution.events import MemoryEventLog
from app.execution.run_executor import RunExecutor, RunPhase, RunStateError, SessionNotFoundError
from app.llm.types import LLMRequest, LLMResponse, Role
from app.main import create_app
from app.mcp.config import MCPConfig
from app.orchestration import prompts
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.graph import checkpoint_serde
from app.orchestration.state import CellStatus, TaskStatus
from app.persistence.store import MemoryRunStore
from app.tools.cache import MemoryToolCache, ToolResultCache
from app.tools.executor import InvocationStatus, ToolExecutor
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistry
from tests.fakes import gateway_with
from tests.graph_fakes import DEFAULT_FACTS, FakeLLM, standard_research, task_question, web_tools
from tests.unit.test_graph import KNOWN, SUFFICIENT, TWO_PLUS_ANALYZE


class Backends:
    """Storage shared by several executors, as Postgres and Redis are shared by successive processes."""

    def __init__(self) -> None:
        self.saver = InMemorySaver(serde=checkpoint_serde())
        self.store = MemoryRunStore()
        self.events = MemoryEventLog()
        self.caches: dict[str, MemoryToolCache] = {}

    def cache(self, run_id: str) -> ToolResultCache:
        return self.caches.setdefault(run_id, MemoryToolCache())

    def executor(self, llm: FakeLLM, facts: dict[str, dict[str, str]] | None = None) -> RunExecutor:
        registry = ToolRegistry()
        web_tools(registry, facts)
        deps = GraphDeps(
            gateway=gateway_with(llm),  # type: ignore[arg-type]
            registry=registry,
            executor=ToolExecutor(registry, ToolPolicy()),
            cache_factory=self.cache,
        )
        return RunExecutor(deps, checkpointer=self.saver, store=self.store, events=self.events)


# ---- sessions and follow-up runs ----------------------------------------------------------------


async def test_runs_get_a_session_and_unknown_sessions_are_rejected() -> None:
    runs = Backends().executor(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    record = await runs.start("Compare Acme and Globex")
    assert record.session_id is not None
    assert (await runs.get_session(record.session_id)).title == "Compare Acme and Globex"
    await runs.wait(record.id, timeout=10)
    with pytest.raises(SessionNotFoundError):
        await runs.start("x", session_id="missing")
    other = await runs.create_session("other")
    with pytest.raises(RunStateError):
        await runs.start("x", session_id=other.id, parent_run_id=record.id)


async def test_completed_run_results_are_saved() -> None:
    backends = Backends()
    runs = backends.executor(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    record = await runs.wait((await runs.start("Compare")).id, timeout=10)
    saved = backends.store.results[record.id]
    assert saved.report is not None and saved.report.markdown.startswith("# Compare")
    assert len(saved.findings) == 4 and {t.status for t in saved.tasks} == {TaskStatus.DONE}
    assert saved.usage is not None and saved.usage.tool_calls == 4
    stored = await backends.store.get_run(record.id)
    assert stored is not None and stored.phase is RunPhase.COMPLETED


async def test_follow_up_run_recalls_findings_and_researches_only_open_cells() -> None:
    backends = Backends()
    facts = {"Acme": dict(DEFAULT_FACTS["Acme"])}  # the web knows nothing about Globex yet
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT])
    runs = backends.executor(llm, facts)
    first = await runs.wait((await runs.start("Compare", limits=RunLimits(max_rounds=1))).id, timeout=10)
    first_state = await runs.state(first.id)
    statuses = {(c.subject, c.status) for c in first_state["evaluation"].coverage.cells}
    assert statuses == {("Acme", CellStatus.COVERED), ("Globex", CellStatus.MISSING)}

    facts["Globex"] = dict(DEFAULT_FACTS["Globex"])  # now it does
    plans_before = len(llm.calls_for(prompts.PLAN_SYSTEM.format(max_tasks=RunLimits().max_tasks_per_plan)))
    second = await runs.start("Compare again", session_id=first.session_id, parent_run_id=first.id)
    second = await runs.wait(second.id, timeout=10)
    assert second.phase is RunPhase.COMPLETED

    events = {e.type: e.data for e in await runs.events(second.id)}
    assert events["session_recalled"]["findings"] == 2 and events["session_recalled"]["runs"] == [first.id]
    assert events["plan_created"]["follow_up"] is True
    state = await runs.state(second.id)
    assert {(t.entity, t.attribute) for t in state["tasks"].values()} == {
        ("Globex", "pricing"),
        ("Globex", "features"),
    }
    assert {c.status for c in state["evaluation"].coverage.cells} == {CellStatus.COVERED}
    # The planner LLM was not consulted for the follow-up; no Acme research was repeated.
    assert (
        len(llm.calls_for(prompts.PLAN_SYSTEM.format(max_tasks=RunLimits().max_tasks_per_plan)))
        == plans_before
    )
    assert "Acme" not in " ".join(t.question for t in state["tasks"].values())
    session_findings = await backends.store.session_findings(first.session_id or "")
    assert {(f.subject, f.attribute) for f in session_findings if f.verified} == {
        (subject, attribute) for subject in ("Acme", "Globex") for attribute in ("pricing", "features")
    }


async def test_follow_up_with_everything_covered_runs_no_tasks() -> None:
    backends = Backends()
    runs = backends.executor(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    first = await runs.wait((await runs.start("Compare")).id, timeout=10)
    second = await runs.wait((await runs.start("Again", session_id=first.session_id)).id, timeout=10)
    assert second.phase is RunPhase.COMPLETED
    state = await runs.state(second.id)
    assert state["tasks"] == {} and state["usage"].tool_calls == 0
    assert state["report"] is not None and len(state["findings"]) == 4


# ---- crash recovery -----------------------------------------------------------------------------


class SecondStepGate:
    """Blocks a task about `topic` at its second research step, i.e. after its search already ran."""

    def __init__(self, topic: str) -> None:
        self.topic = topic
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, request: LLMRequest) -> LLMResponse:
        tool_msgs = [m for m in request.messages if m.role is Role.TOOL]
        if self.topic in task_question(request) and tool_msgs:
            self.reached.set()
            await self.release.wait()
        return standard_research(request)


async def test_new_executor_recovers_interrupted_run_without_repeating_work() -> None:
    """Process A dies mid-superstep (Globex done, Acme between its search and its fetch); process B,
    sharing only storage, resumes it: no completed task re-runs and no tool call is made twice."""
    backends = Backends()
    gate = SecondStepGate("Acme")
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], research=gate)
    process_a = backends.executor(llm)
    record = await process_a.start("Compare", limits=RunLimits(max_parallel_tasks=2))
    await asyncio.wait_for(gate.reached.wait(), timeout=5)

    async def globex_done() -> None:
        while True:
            events = await process_a.events(record.id)
            if any(e.type == "task_completed" and e.data["task_id"] == "r1-t2" for e in events):
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(globex_done(), timeout=5)
    await process_a.shutdown()  # the process goes away; the run is suspended, not cancelled
    stored = await backends.store.get_run(record.id)
    assert stored is not None and stored.phase is RunPhase.RUNNING

    def research_calls(topic: str) -> int:
        return sum(1 for r in llm.calls_for(prompts.RESEARCH_SYSTEM) if topic in task_question(r))

    globex_before = research_calls("Globex")
    gate.release.set()
    process_b = backends.executor(llm)
    assert await process_b.recover() == [record.id]
    final = await process_b.wait(record.id, timeout=10)

    assert final.phase is RunPhase.COMPLETED
    assert research_calls("Globex") == globex_before
    state = await process_b.state(record.id)
    assert {t.status for t in state["tasks"].values()} == {TaskStatus.DONE}

    calls = await backends.store.invocations(record.id)
    executed = Counter(c.args_hash for c in calls if c.status is InvocationStatus.SUCCEEDED)
    assert executed and max(executed.values()) == 1  # no tool call executed twice
    cached = [c for c in calls if c.status is InvocationStatus.CACHED]
    assert [c.tool for c in cached] == ["web__search"]  # Acme's search, answered from the cache
    kinds = [e.type for e in await process_b.events(record.id)]
    assert "run_suspended" in kinds and "run_recovered" in kinds
    seqs = [e.seq for e in await process_b.events(record.id)]
    assert seqs == sorted(set(seqs))


async def test_recover_restarts_a_run_that_died_before_its_first_checkpoint() -> None:
    backends = Backends()
    runs = backends.executor(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    session = await runs.create_session("s")
    from app.execution.records import RunRecord

    orphan = RunRecord(id="orphan", objective="Compare", session_id=session.id, limits=RunLimits())
    await backends.store.save_run(orphan)
    assert await runs.recover() == ["orphan"]
    assert (await runs.wait("orphan", timeout=10)).phase is RunPhase.COMPLETED


async def test_cancel_still_marks_runs_cancelled() -> None:
    backends = Backends()
    gate = SecondStepGate("Acme")
    runs = backends.executor(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], research=gate))
    record = await runs.start("x")
    await asyncio.wait_for(gate.reached.wait(), timeout=5)
    await runs.cancel(record.id)
    stored = await backends.store.get_run(record.id)
    assert stored is not None and stored.phase is RunPhase.CANCELLED
    assert await runs.recover() == []


# ---- event log and cache ------------------------------------------------------------------------


async def test_memory_event_log_sequences_and_bounds() -> None:
    log = MemoryEventLog(max_events=3)
    for i in range(5):
        log.append("r", "e", {"i": i})
    events = await log.read("r")
    assert [e.seq for e in events] == [3, 4, 5]
    assert [e.seq for e in await log.read("r", after=4)] == [5]
    assert await log.read("other") == []


async def test_invocations_carry_task_ids() -> None:
    backends = Backends()
    runs = backends.executor(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    record = await runs.wait((await runs.start("x")).id, timeout=10)
    task_ids = {task_id for _, task_id in backends.store.tool_calls[record.id].values()}
    assert task_ids == {"r1-t1", "r1-t2"}


# ---- API ----------------------------------------------------------------------------------------

TOKEN = "dev-token"  # noqa: S105 - test fixture
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT])
    settings = Settings(
        app_env="test", api_token=SecretStr(TOKEN), anthropic_api_key=None, database_url=None, redis_url=None
    )
    container = build_container(settings, gateway=gateway_with(llm), mcp_config=MCPConfig())  # type: ignore[arg-type]
    web_tools(container.registry)
    with TestClient(create_app(settings, container=container)) as c:
        yield c


def wait_done(client: TestClient, run_id: str) -> dict[str, Any]:
    with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers=AUTH) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        text = "".join(resp.iter_text())
    assert text.rstrip().endswith('data: {"phase": "completed"}'), text[-300:]
    body: dict[str, Any] = client.get(f"/api/v1/runs/{run_id}", headers=AUTH).json()
    body["_stream"] = text
    return body


def test_sse_stream_replays_events_and_honours_last_event_id(client: TestClient) -> None:
    run_id = client.post("/api/v1/runs", json={"objective": "Compare"}, headers=AUTH).json()["id"]
    body = wait_done(client, run_id)
    stream = body["_stream"]
    assert stream.startswith("id: 1\nevent: run_queued\ndata: ")
    assert "event: report_ready" in stream

    events = client.get(f"/api/v1/runs/{run_id}/events", headers=AUTH).json()
    last = events[-1]["seq"]
    with client.stream(
        "GET", f"/api/v1/runs/{run_id}/stream", headers={**AUTH, "Last-Event-ID": str(last - 1)}
    ) as resp:
        tail = "".join(resp.iter_text())
    assert tail.startswith(f"id: {last}\n") and tail.count("id: ") == 1


def test_sessions_api_and_follow_up_run(client: TestClient) -> None:
    created = client.post("/api/v1/sessions", json={"title": "CRM research"}, headers=AUTH)
    assert created.status_code == 201
    session_id = created.json()["id"]

    first = client.post(
        "/api/v1/runs", json={"objective": "Compare Acme and Globex", "session_id": session_id}, headers=AUTH
    ).json()
    assert first["session_id"] == session_id
    wait_done(client, first["id"])

    follow = client.post(
        f"/api/v1/sessions/{session_id}/runs",
        json={"objective": "Compare again", "parent_run_id": first["id"]},
        headers=AUTH,
    )
    assert follow.status_code == 202 and follow.json()["parent_run_id"] == first["id"]
    body = wait_done(client, follow.json()["id"])
    assert body["tasks"] == [] and len(body["findings"]) == 4

    detail = client.get(f"/api/v1/sessions/{session_id}", headers=AUTH).json()
    assert [r["id"] for r in detail["runs"]] == [follow.json()["id"], first["id"]]
    findings = client.get(f"/api/v1/sessions/{session_id}/findings", headers=AUTH).json()
    assert len(findings) == 4 and all(f["verified"] for f in findings)
    assert session_id in {s["id"] for s in client.get("/api/v1/sessions", headers=AUTH).json()}

    calls = client.get(f"/api/v1/runs/{first['id']}/tool-calls", headers=AUTH).json()
    assert len(calls) == 4 and {c["status"] for c in calls} == {"succeeded"}


def test_sessions_api_errors(client: TestClient) -> None:
    assert client.get("/api/v1/sessions/nope", headers=AUTH).status_code == 404
    assert client.get("/api/v1/sessions/nope/findings", headers=AUTH).status_code == 404
    assert client.post("/api/v1/sessions/nope/runs", json={"objective": "x"}, headers=AUTH).status_code == 404
    assert (
        client.post("/api/v1/runs", json={"objective": "x", "session_id": "nope"}, headers=AUTH).status_code
        == 404
    )
    session_id = client.post("/api/v1/sessions", json={"title": "t"}, headers=AUTH).json()["id"]
    missing_parent = client.post(
        f"/api/v1/sessions/{session_id}/runs", json={"objective": "x", "parent_run_id": "nope"}, headers=AUTH
    )
    assert missing_parent.status_code == 404
