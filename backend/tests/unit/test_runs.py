from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.core.container import build_container
from app.execution.run_executor import RunExecutor, RunPhase, RunStateError
from app.llm.types import LLMRequest, LLMResponse
from app.main import create_app
from app.mcp.config import MCPConfig
from app.orchestration import prompts
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.state import TaskSpec, TaskStatus
from app.tools.executor import ToolExecutor
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistry
from tests.fakes import gateway_with
from tests.graph_fakes import FakeLLM, standard_research, task_question, web_tools
from tests.unit.test_graph import KNOWN, SUFFICIENT, TWO_PLUS_ANALYZE


def executor_for(llm: FakeLLM) -> RunExecutor:
    registry = ToolRegistry()
    web_tools(registry)
    deps = GraphDeps(
        gateway=gateway_with(llm), registry=registry, executor=ToolExecutor(registry, ToolPolicy())
    )  # type: ignore[arg-type]
    return RunExecutor(deps)


async def test_run_completes_and_records_events() -> None:
    runs = executor_for(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    record = await runs.start("Compare Acme and Globex")
    record = await runs.wait(record.id, timeout=10)
    assert record.phase is RunPhase.COMPLETED and record.finished_at is not None
    kinds = [e.type for e in (await runs.events(record.id))]
    assert kinds[0] == "run_queued"
    assert {"task_spec", "plan_created", "task_started", "tool_call", "evaluation", "report_ready"} <= set(
        kinds
    )
    assert [e.seq for e in (await runs.events(record.id))] == list(range(1, len(kinds) + 1))
    assert (await runs.events(record.id, after=len(kinds) - 1))[0].type == "run_status"
    state = await runs.state(record.id)
    assert state["report"].markdown.startswith("# Compare Acme and Globex")


async def test_clarification_round_trip() -> None:
    asks = TaskSpec(goal="g", needs_clarification=True, clarification_questions=["Which region?"])
    llm = FakeLLM(spec=[asks, KNOWN], plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT])
    runs = executor_for(llm)
    record = await runs.start("Research CRMs", limits=RunLimits(allow_clarification=True))
    record = await runs.wait(record.id, timeout=10)
    assert record.phase is RunPhase.AWAITING_INPUT
    assert record.awaiting is not None and record.awaiting.pop("interrupt_id")
    assert record.awaiting == {"type": "clarification", "questions": ["Which region?"]}

    await runs.answer_clarification(record.id, "Europe")
    record = await runs.wait(record.id, timeout=10)
    assert record.phase is RunPhase.COMPLETED
    with pytest.raises(RunStateError):
        await runs.answer_clarification(record.id, "again")


class Gate:
    """Research behaviour that blocks tasks about `blocked_on` until released."""

    def __init__(self, blocked_on: str) -> None:
        self.blocked_on = blocked_on
        self.release = asyncio.Event()
        self.reached = asyncio.Event()

    async def __call__(self, request: LLMRequest) -> LLMResponse:
        if self.blocked_on in task_question(request):
            self.reached.set()
            await self.release.wait()
        return standard_research(request)


async def test_cancel_stops_a_running_run() -> None:
    gate = Gate("Acme")
    runs = executor_for(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], research=gate))
    record = await runs.start("x")
    await asyncio.wait_for(gate.reached.wait(), timeout=5)
    record = await runs.cancel(record.id)
    assert record.phase is RunPhase.CANCELLED


async def test_interrupted_run_resumes_without_repeating_completed_tasks() -> None:
    """Simulates a crash mid-superstep: Globex's research finished, Acme's was stuck when the run died."""
    gate = Gate("Acme")
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], research=gate)
    runs = executor_for(llm)
    record = await runs.start("Compare", limits=RunLimits(max_parallel_tasks=2))
    await asyncio.wait_for(gate.reached.wait(), timeout=5)

    async def globex_done() -> None:
        while True:
            if any(
                e.type == "task_completed" and e.data["task_id"] == "r1-t2"
                for e in (await runs.events(record.id))
            ):
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(globex_done(), timeout=5)
    await runs.cancel(record.id)  # the "crash"

    def research_calls(topic: str) -> int:
        return sum(1 for r in llm.calls_for(prompts.RESEARCH_SYSTEM) if topic in task_question(r))

    globex_calls_before = research_calls("Globex")
    gate.release.set()
    await runs.resume_interrupted(record.id)
    record = await runs.wait(record.id, timeout=10)

    assert record.phase is RunPhase.COMPLETED
    assert research_calls("Globex") == globex_calls_before  # completed work was not redone
    state = await runs.state(record.id)
    assert {t.status for t in state["tasks"].values()} == {TaskStatus.DONE}
    assert state["report"] is not None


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


def poll(client: TestClient, run_id: str, until: set[str], limit_s: float = 10) -> dict[str, Any]:
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        body: dict[str, Any] = client.get(f"/api/v1/runs/{run_id}", headers=AUTH).json()
        if body["phase"] in until:
            return body
        time.sleep(0.05)
    raise AssertionError(f"run did not reach {until}")


def test_run_lifecycle_over_http(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/runs",
        json={"objective": "Compare Acme and Globex", "options": {"max_rounds": 2}},
        headers=AUTH,
    )
    assert resp.status_code == 202
    run_id = resp.json()["id"]

    body = poll(client, run_id, {"completed", "failed"})
    assert body["phase"] == "completed", body
    assert body["limits"]["max_rounds"] == 2
    assert body["task_spec"]["entities"] == ["Acme", "Globex"]
    assert {t["status"] for t in body["tasks"]} == {"done"}
    assert {t["evidence"] for t in body["tasks"] if t["kind"] == "research"} == {"pages"}
    assert body["usage"]["tool_calls"] == 4
    assert body["report"]["is_partial"] is False
    assert len(body["findings"]) == 4 and all(f["verified"] for f in body["findings"])
    assert {c["status"] for c in body["coverage"]["cells"]} == {"covered"}
    assert body["report"]["metrics"]["verification_rate"] == 1.0
    assert body["sources"][0]["source_type"] == "unknown"
    # fields the frontend shows: the task's question and target, and which tasks found each source
    assert all(t["question"] and t["attempts"] == 1 for t in body["tasks"])
    assert all("entity" in t and "attribute" in t for t in body["tasks"])  # set only on targeted tasks
    task_ids = {t["id"] for t in body["tasks"]}
    assert all(s["task_ids"] and set(s["task_ids"]) <= task_ids for s in body["sources"])

    events = client.get(f"/api/v1/runs/{run_id}/events?after=0", headers=AUTH).json()
    assert events[0]["type"] == "run_queued"
    later = client.get(f"/api/v1/runs/{run_id}/events?after={events[-2]['seq']}", headers=AUTH).json()
    assert len(later) == 1

    report = client.get(f"/api/v1/runs/{run_id}/report", headers=AUTH)
    assert report.status_code == 200
    assert report.headers["content-type"].startswith("text/markdown")
    assert "attachment" in report.headers["content-disposition"]

    assert [r["id"] for r in client.get("/api/v1/runs", headers=AUTH).json()] == [run_id]


def test_run_api_errors(client: TestClient) -> None:
    assert client.get("/api/v1/runs/nope", headers=AUTH).status_code == 404
    assert (
        client.post("/api/v1/runs", json={"objective": "x", "profile": "nope"}, headers=AUTH).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/runs", json={"objective": "x", "options": {"max_rounds": 99}}, headers=AUTH
        ).status_code
        == 422
    )
    run_id = client.post("/api/v1/runs", json={"objective": "x"}, headers=AUTH).json()["id"]
    poll(client, run_id, {"completed", "failed"})
    conflict = client.post(f"/api/v1/runs/{run_id}/clarification", json={"answer": "y"}, headers=AUTH)
    assert conflict.status_code == 409
    assert client.get("/api/v1/runs", headers={}).status_code == 401


async def test_checkpoints_load_without_unregistered_type_warnings(caplog: pytest.LogCaptureFixture) -> None:
    runs = executor_for(FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT]))
    record = await runs.wait((await runs.start("x")).id, timeout=10)
    state = await runs.state(record.id)
    assert record.phase is RunPhase.COMPLETED
    assert type(state["report"]).__name__ == "Report"
    assert type(state["limits"]).__name__ == "RunLimits"
    assert all(type(t).__name__ == "PlanTask" for t in state["tasks"].values())
    assert "unregistered type" not in caplog.text


async def test_uncited_narrative_is_flagged() -> None:
    narrative = (
        "## Executive summary\n" + "Acme and Globex are both strong products with a long history. " * 3
    )
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], report=narrative)
    runs = executor_for(llm)
    record = await runs.wait((await runs.start("x")).id, timeout=10)
    report = (await runs.state(record.id))["report"]
    assert report.metrics.uncited_paragraphs == 1 and report.metrics.cited_findings == 0
    assert any("carry no citation" in w for w in report.warnings)
    assert "## Comparison" in report.markdown  # the table is still built and cited in code
