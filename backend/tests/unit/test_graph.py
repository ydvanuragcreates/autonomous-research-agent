from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.orchestration import prompts
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.graph import build_research_graph, checkpoint_serde, initial_state, run_config
from app.orchestration.nodes.planning import build_plan
from app.orchestration.state import (
    DiscoveredEntities,
    EvaluationVerdict,
    Evidence,
    GapItem,
    PlannedTask,
    PlanOutput,
    TaskKind,
    TaskSpec,
    TaskStatus,
)
from app.tools.executor import ToolExecutor
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistry
from tests.fakes import gateway_with
from tests.graph_fakes import FailingResearch, FakeLLM, snippet_only_research, web_tools

KNOWN = TaskSpec(
    goal="Compare Acme and Globex", entities=["Acme", "Globex"], attributes=["pricing", "features"]
)
TWO_PLUS_ANALYZE = PlanOutput(
    tasks=[
        PlannedTask(id="t1", title="Acme", kind="research", question="Acme pricing and features"),
        PlannedTask(id="t2", title="Globex", kind="research", question="Globex pricing and features"),
        PlannedTask(
            id="t3", title="Compare", kind="analyze", question="Compare them", depends_on=["t1", "t2"]
        ),
    ]
)
SUFFICIENT = EvaluationVerdict(sufficient=True)


class Harness:
    def __init__(
        self, llm: FakeLLM, facts: dict[str, dict[str, str]] | None = None, page_extra: str = ""
    ) -> None:
        self.llm = llm
        self.events: list[tuple[str, dict[str, Any]]] = []
        registry = ToolRegistry()
        web_tools(registry, facts, page_extra)
        self.deps = GraphDeps(
            gateway=gateway_with(llm),  # type: ignore[arg-type]
            registry=registry,
            executor=ToolExecutor(registry, ToolPolicy()),
            emit=lambda run_id, kind, data: self.events.append((kind, data)),
        )
        self.saver = InMemorySaver(serde=checkpoint_serde())
        self.graph = build_research_graph(self.deps, checkpointer=self.saver)

    async def run(
        self, objective: str = "objective", limits: RunLimits | None = None, run_id: str = "run1"
    ) -> dict[str, Any]:
        limits = limits or RunLimits()
        state = initial_state(objective, limits=limits, run_id=run_id)
        return await self.graph.ainvoke(state, run_config(run_id, limits))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.events]


async def test_full_run_with_parallel_research_and_cited_report() -> None:
    llm = FakeLLM(
        spec=KNOWN,
        plan=TWO_PLUS_ANALYZE,
        verdicts=[SUFFICIENT],
        report=(
            "# Model title\n\n## Executive summary\nAcme is cheaper [F2]. Globex has SSO [F3, F4]. "
            "Bogus [9]. Unknown [F99].\n\n## Analysis\nDetails [F1].\n\n## Conclusions\nDone.\n\n## Sources\n1. x"
        ),
    )
    h = Harness(llm)
    final = await h.run()

    tasks = final["tasks"]
    assert {t.status for t in tasks.values()} == {TaskStatus.DONE}
    # Both research tasks started before either finished: they ran in parallel.
    kinds = h.kinds()
    assert kinds.index("task_completed") > [i for i, k in enumerate(kinds) if k == "task_started"][1]
    # Analysis saw both research results.
    analyze_request = llm.calls_for(prompts.ANALYZE_SYSTEM)[0].messages[-1].content
    assert "Acme" in analyze_request and "Globex" in analyze_request

    results = final["results"]
    assert all(results[t].evidence is Evidence.PAGES for t in ("r1-t1", "r1-t2"))
    assert len([s for s in final["sources"].values() if s.kind == "page"]) == 2
    assert final["usage"].tool_calls == 4

    # Four facts extracted from the two pages and verified against their text.
    findings = final["findings"]
    assert len(findings) == 4 and all(f.verified for f in findings.values())
    assert {(f.subject, f.attribute, f.value) for f in findings.values()} >= {
        ("Acme", "pricing", "$10 per month")
    }

    report = final["report"]
    md = report.markdown
    assert not report.is_partial
    assert md.startswith("# Compare Acme and Globex\n")  # title from the task spec, model title dropped
    assert "Model title" not in md and "1. x" not in md  # model-written sources section dropped
    # The writer saw labelled findings, never URLs or source numbers.
    report_prompt = llm.calls_for(prompts.REPORT_SYSTEM)[0].messages[-1].content
    assert "[F1] Acme | features: SSO and audit logs" in report_prompt and "https://" not in report_prompt
    # Labels became source numbers; invented markers were removed.
    assert "[F" not in md.split("## Report generation notes")[0]
    assert "Bogus." in md and "Removed 1 citation marker(s)" in md and "unknown findings: F99" in md
    # Comparison table built in code, placed after the executive summary.
    assert md.index("## Executive summary") < md.index("## Comparison") < md.index("## Analysis")
    assert "| **Acme** | $10 per month [" in md
    assert len(report.cited_source_ids) == 2 and "## Sources\n\n1. [" in md
    assert report.metrics.verified_findings == 4 and report.metrics.verification_rate == 1.0
    assert report.metrics.coverage_ratio == 1.0 and report.metrics.cited_findings == 4


async def test_discovery_expands_into_entity_tasks_and_drops_invented_names() -> None:
    spec = TaskSpec(
        goal="Top AI recruiting platforms",
        discover_entities=True,
        entity_type="platforms",
        entity_count=3,
        attributes=["pricing"],
    )
    plan = PlanOutput(
        tasks=[
            PlannedTask(id="t1", title="Find them", kind="discover", question="Which platforms lead?"),
            PlannedTask(id="t2", title="Compare", kind="analyze", question="Compare", depends_on=["t1"]),
        ]
    )

    def research(request: Any) -> Any:
        from tests.graph_fakes import reply, standard_research, task_question

        if "Which platforms lead" in task_question(request):
            result = standard_research(request)
            if not result.tool_calls:
                return reply("- HireCo and TalentAI lead the market (https://src.test/which-platforms-lead)")
            return result
        return standard_research(request)

    llm = FakeLLM(
        spec=spec,
        plan=plan,
        verdicts=[SUFFICIENT],
        research=research,
        entities=DiscoveredEntities(entities=["HireCo", "TalentAI", "Phantom Corp"]),
    )
    h = Harness(llm, page_extra="HireCo and TalentAI lead the market.")
    final = await h.run()
    tasks = final["tasks"]
    assert final["entities"] == ["HireCo", "TalentAI"]  # "Phantom Corp" never appeared in any tool output
    entity_tasks = {t.entity for t in tasks.values() if t.entity}
    assert entity_tasks == {"HireCo", "TalentAI"}
    analyze = tasks["r1-t2"]
    assert set(analyze.depends_on) == {"r1-t1", "r1-ent-hireco", "r1-ent-talentai"}
    assert analyze.status is TaskStatus.DONE
    analyze_input = llm.calls_for(prompts.ANALYZE_SYSTEM)[0].messages[-1].content
    assert "Research HireCo" in analyze_input and "Research TalentAI" in analyze_input


async def test_gap_rounds_are_bounded_and_reported() -> None:
    gap = EvaluationVerdict(
        sufficient=False, gaps=[GapItem(question="What does Acme charge enterprises?", reason="missing")]
    )
    gap2 = EvaluationVerdict(
        sufficient=False, gaps=[GapItem(question="Is Globex profitable?", reason="missing")]
    )
    # Without attributes there is no coverage matrix, so the LLM judge decides.
    open_spec = TaskSpec(goal="Learn about Acme and Globex", entities=["Acme", "Globex"])
    llm = FakeLLM(spec=open_spec, plan=TWO_PLUS_ANALYZE, verdicts=[gap, gap2])
    h = Harness(llm)
    final = await h.run(limits=RunLimits(max_rounds=2))
    tasks = final["tasks"]
    assert "r2-gap1" in tasks and tasks["r2-gap1"].status is TaskStatus.DONE
    assert final["round"] == 2
    assert len(llm.calls_for(prompts.EVALUATE_SYSTEM)) == 2
    report = final["report"]
    assert report.is_partial
    assert "Open question: Is Globex profitable?" in report.markdown
    assert "research-round limit (2) was reached" in report.markdown


async def test_budget_exhaustion_stops_research_and_marks_report_partial() -> None:
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT])
    h = Harness(llm)
    final = await h.run(limits=RunLimits(max_tool_calls=2, max_parallel_tasks=1))
    assert final["stop_reason"] == "tool-call budget reached (2)"
    assert final["usage"].tool_calls == 2
    assert final["report"].is_partial
    assert "Research stopped early: tool-call budget reached (2)." in final["report"].markdown
    assert "budget_exhausted" in h.kinds()
    assert not llm.calls_for(prompts.EVALUATE_SYSTEM)  # no evaluation once the budget is gone
    assert any(t.status is TaskStatus.PENDING for t in final["tasks"].values())


async def test_evidence_gate_nudges_once_then_code_reads_the_page() -> None:
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], research=snippet_only_research)
    h = Harness(llm)
    final = await h.run(limits=RunLimits(max_rounds=1))
    nudged = [
        r
        for r in llm.calls_for(prompts.RESEARCH_SYSTEM)
        if "read at least one source page" in r.messages[-1].content
    ]
    assert len(nudged) == 2  # once per research task
    assert "https://src.test/" in nudged[0].messages[-1].content  # candidate URLs offered
    # The model never fetched, so the top-up fetched the search result itself, via the executor.
    auto = [d for k, d in h.events if k == "tool_call" and d.get("auto")]
    assert len(auto) == 2 and all(d["status"] == "succeeded" for d in auto)
    assert final["results"]["r1-t1"].evidence is Evidence.PAGES
    assert len(final["findings"]) == 4 and all(f.verified for f in final["findings"].values())


async def test_snippet_only_when_no_page_can_be_read() -> None:
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT], research=snippet_only_research)
    h = Harness(llm)
    h.deps.registry.unregister_server("web")
    from tests.graph_fakes import web_search_only

    web_search_only(h.deps.registry)
    final = await h.run(limits=RunLimits(max_rounds=1))
    assert final["results"]["r1-t1"].evidence is Evidence.SNIPPETS_ONLY
    md = final["report"].markdown
    assert "No source page was read for: Acme." in md
    assert not final["findings"]  # nothing is extracted from snippets
    assert "No finding could be verified" in md and "| **Acme** | Not found in sources reviewed" in md


async def test_planner_failure_falls_back_to_deterministic_plan() -> None:
    llm = FakeLLM(spec=KNOWN, plan=ValueError("garbage"), verdicts=[SUFFICIENT])
    h = Harness(llm)
    final = await h.run()
    tasks = final["tasks"]
    assert {t.entity for t in tasks.values() if t.kind is TaskKind.RESEARCH} == {"Acme", "Globex"}
    assert any(t.kind is TaskKind.ANALYZE for t in tasks.values())
    assert "plan_fallback" in h.kinds()


async def test_failed_task_blocks_dependents_then_is_retried() -> None:
    llm = FakeLLM(
        spec=KNOWN,
        plan=TWO_PLUS_ANALYZE,
        verdicts=[EvaluationVerdict(sufficient=False), SUFFICIENT],
        research=FailingResearch("Acme", times=1),
    )
    h = Harness(llm)
    final = await h.run()
    tasks = final["tasks"]
    assert tasks["r1-t1"].status is TaskStatus.DONE and tasks["r1-t1"].attempts == 2
    assert tasks["r1-t3"].status is TaskStatus.DONE  # was blocked, unblocked by the retry
    completed = [d for k, d in h.events if k == "task_completed" and d["task_id"] == "r1-t1"]
    assert [d["status"] for d in completed] == ["failed", "done"]
    assert not final["report"].is_partial


async def test_clarification_interrupts_and_resumes() -> None:
    asks = TaskSpec(goal="Research CRMs", needs_clarification=True, clarification_questions=["Which region?"])
    clear = TaskSpec(goal="Research CRMs in Europe", entities=["Acme", "Globex"])
    llm = FakeLLM(spec=[asks, clear], plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT])
    h = Harness(llm)
    limits = RunLimits(allow_clarification=True)
    first = await h.run("Research CRMs", limits=limits, run_id="clar")
    assert first["__interrupt__"][0].value == {"type": "clarification", "questions": ["Which region?"]}
    assert "report" not in first

    final = await h.graph.ainvoke(Command(resume="Europe only"), run_config("clar", limits))
    assert final["report"] is not None
    understand_calls = [r for r in llm.requests if (r.response_schema or {}).get("title") == "TaskSpec"]
    assert len(understand_calls) == 2
    assert "Clarification from the user:\nEurope only" in understand_calls[1].messages[-1].content


async def test_clarification_is_skipped_when_not_allowed() -> None:
    asks = TaskSpec(goal="g", entities=["Acme"], needs_clarification=True, clarification_questions=["?"])
    llm = FakeLLM(spec=asks, plan=TWO_PLUS_ANALYZE, verdicts=[SUFFICIENT])
    final = await Harness(llm).run()
    assert "__interrupt__" not in final and final["report"] is not None


def test_plan_validation_drops_bad_edges_and_caps_size() -> None:
    planned = [
        PlannedTask(id="t1", title="a", kind="research", question="q1", depends_on=["t2", "ghost", "t1"]),
        PlannedTask(id="t2", title="b", kind="research", question="q2", depends_on=["t1"]),
        PlannedTask(id="t2", title="dup", kind="research", question="q2b"),
        PlannedTask(id="t3", title="c", kind="discover", question="q3"),
        PlannedTask(id="t4", title="d", kind="research", question="   "),
        PlannedTask(id="t5", title="e", kind="research", question="q5"),
        PlannedTask(id="t6", title="f", kind="research", question="q6"),
    ]
    tasks = build_plan(planned, KNOWN, round_=1, existing=set(), limits=RunLimits(max_tasks_per_plan=4))
    assert set(tasks) == {"r1-t1", "r1-t2", "r1-t3", "r1-t5"}  # dup, blank and over-cap dropped
    edges = {(k, d) for k, t in tasks.items() for d in t.depends_on}
    assert len(edges & {("r1-t1", "r1-t2"), ("r1-t2", "r1-t1")}) == 1  # cycle broken
    assert tasks["r1-t3"].kind is TaskKind.RESEARCH  # entities known: discovery converted


def test_discovery_task_is_enforced() -> None:
    spec = TaskSpec(goal="Top tools", discover_entities=True, entity_count=3)
    planned = [
        PlannedTask(id="t1", title="r", kind="research", question="q"),
        PlannedTask(id="t2", title="a", kind="analyze", question="compare"),
    ]
    tasks = build_plan(planned, spec, round_=1, existing=set(), limits=RunLimits())
    discover = [t for t in tasks.values() if t.kind is TaskKind.DISCOVER]
    assert len(discover) == 1
    assert discover[0].id in tasks["r1-t2"].depends_on


def test_distinct_gaps_and_clip() -> None:
    from app.orchestration.nodes.common import clip
    from app.orchestration.nodes.evaluate import distinct_gaps
    from app.orchestration.state import GapItem

    long_q = "word " * 80
    gaps = [
        GapItem(question="What is X?", reason="r"),
        GapItem(question="what is  x?", reason="dup"),
        GapItem(question="  ", reason="blank"),
        GapItem(question=long_q[:300], reason="cut by decoder"),
    ]
    out = distinct_gaps(gaps)
    assert [g.question for g in out][:1] == ["What is X?"]
    assert len(out) == 2 and out[1].question.endswith("\u2026") and len(out[1].question) <= 300
    assert clip("short", 10) == "short"
    assert clip("alpha beta gamma delta", 12) == "alpha beta\u2026"


async def test_missing_cell_gets_one_targeted_gap_task_then_is_reported() -> None:
    facts = {"Acme": {"pricing": "$10 per month", "features": "SSO"}, "Globex": {"features": "SSO"}}
    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[])
    h = Harness(llm, facts=facts)
    final = await h.run(limits=RunLimits(max_rounds=3))

    gap_tasks = [t for t in final["tasks"].values() if t.id.startswith("r2-gap")]
    assert [(t.entity, t.attribute, t.title) for t in gap_tasks] == [
        ("Globex", "pricing", "Find pricing: Globex")
    ]
    assert not any(t.id.startswith("r3-") for t in final["tasks"].values())  # targeted once only
    assert not llm.calls_for(prompts.EVALUATE_SYSTEM)  # the coverage matrix decided, not the LLM
    evaluation = final["evaluation"]
    assert evaluation.coverage.cell("Globex", "pricing").status.value == "missing"
    md = final["report"].markdown
    assert "| **Globex** | Not found in sources reviewed |" in md
    assert "No verified information for: Globex (pricing)." in md
    assert final["report"].is_partial


async def test_hallucinated_extraction_never_reaches_the_table() -> None:
    from tests.graph_fakes import sentence_extract

    def extract(request: Any) -> list[dict[str, str]]:
        found = sentence_extract(request)
        found.append(
            {
                "subject": "Acme",
                "attribute": "pricing",
                "value": "free forever",
                "claim": "Acme is free.",
                "quote": "Acme is completely free forever for every customer.",
            }
        )
        return found

    llm = FakeLLM(spec=KNOWN, plan=TWO_PLUS_ANALYZE, verdicts=[], extract=extract)
    final = await Harness(llm).run()
    unverified = [f for f in final["findings"].values() if not f.verified]
    assert {f.value for f in unverified} == {"free forever"}
    md = final["report"].markdown
    table = md.split("## Comparison", 1)[1].split("## ", 1)[0]
    assert "free forever" not in table and "$10 per month" in table
    assert "## Unverified claims" in md and "Acme, pricing: free forever (quote not found in the page" in md
    report_prompt = llm.calls_for(prompts.REPORT_SYSTEM)[0].messages[-1].content
    assert "free forever" not in report_prompt  # the writer only sees verified findings
    # The invented claim was "extracted" from both pages: 4 of 6 findings verify.
    assert final["report"].metrics.verification_rate == round(4 / 6, 3)


def test_coverage_gaps_prioritise_missing_then_conflicts() -> None:
    from app.orchestration.nodes.evaluate import coverage_gaps
    from app.orchestration.state import CellStatus, Coverage, CoverageCell, PlanTask

    def cell(s: str, a: str, status: CellStatus, values: list[str] | None = None) -> CoverageCell:
        return CoverageCell(subject=s, attribute=a, status=status, values=values or [])

    coverage = Coverage(
        subjects=["A", "B"],
        attributes=["x", "y"],
        cells=[
            cell("A", "x", CellStatus.CONFLICT, ["1", "2"]),
            cell("A", "y", CellStatus.WEAK, ["3"]),
            cell("B", "x", CellStatus.MISSING),
            cell("B", "y", CellStatus.MISSING),
        ],
    )
    already = {
        "t": PlanTask(id="t", title="t", kind=TaskKind.RESEARCH, question="q", entity="B", attribute="y")
    }
    gaps = coverage_gaps(coverage, already, limit=3)
    assert [(g.subject, g.attribute, g.reason) for g in gaps] == [
        ("B", "x", "no verified finding"),
        ("A", "x", "conflicting values"),
        ("A", "y", "only low-authority sources"),
    ]
    assert "1 vs 2" in gaps[1].question
