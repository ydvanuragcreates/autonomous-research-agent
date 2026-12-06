"""Assembly of the research workflow.

START → understand ─┬→ clarify → understand          (only when clarification is enabled and needed)
                    └→ recall → plan → schedule       (recall: verified findings of earlier session runs)
schedule ─┬→ research_task xN (parallel, Send) → schedule
          ├→ replan (entity expansion) → schedule
          ├→ evaluate ─┬→ replan (gaps, retries) → schedule
          │            └→ report
          └→ report (budget exhausted)
report ─┬→ propose_actions ─┬→ await_approval → execute_actions → END   (only when the user asked for
        │                   └→ execute_actions → END                    an action; see nodes/act.py)
        └→ END
"""

from __future__ import annotations

import inspect
import uuid
from enum import Enum
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel

from app.orchestration import state as state_module
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.act import (
    make_await_approval,
    make_execute_actions,
    make_propose_actions,
    route_after_proposal,
    route_after_report,
)
from app.orchestration.nodes.evaluate import make_evaluate, route_evaluate
from app.orchestration.nodes.planning import make_plan, make_replan, make_schedule, route_schedule
from app.orchestration.nodes.recall import make_recall
from app.orchestration.nodes.report import make_report
from app.orchestration.nodes.research import make_research_task
from app.orchestration.nodes.understand import make_clarify, make_understand, route_after_understand
from app.orchestration.state import ResearchState, RunStatus, UsageDelta


def build_research_graph(
    deps: GraphDeps, *, checkpointer: BaseCheckpointSaver[Any] | None = None
) -> CompiledStateGraph[Any, Any, Any, Any]:
    graph = StateGraph(ResearchState)
    graph.add_node("understand", make_understand(deps))
    graph.add_node("clarify", make_clarify(deps))
    graph.add_node("recall", make_recall(deps))
    graph.add_node("plan", make_plan(deps))
    graph.add_node("schedule", make_schedule(deps))
    graph.add_node("research_task", make_research_task(deps))
    graph.add_node("replan", make_replan(deps))
    graph.add_node("evaluate", make_evaluate(deps))
    graph.add_node("report", make_report(deps))
    graph.add_node("propose_actions", make_propose_actions(deps))
    graph.add_node("await_approval", make_await_approval(deps))
    graph.add_node("execute_actions", make_execute_actions(deps))

    graph.add_edge(START, "understand")
    graph.add_conditional_edges(
        "understand", route_after_understand, {"clarify": "clarify", "plan": "recall"}
    )
    graph.add_edge("recall", "plan")
    graph.add_edge("clarify", "understand")
    graph.add_edge("plan", "schedule")
    graph.add_conditional_edges("schedule", route_schedule, ["research_task", "replan", "evaluate", "report"])
    graph.add_edge("research_task", "schedule")
    graph.add_edge("replan", "schedule")
    graph.add_conditional_edges("evaluate", route_evaluate, ["replan", "report"])
    graph.add_conditional_edges("report", route_after_report, ["propose_actions", END])
    graph.add_conditional_edges(
        "propose_actions", route_after_proposal, ["await_approval", "execute_actions"]
    )
    graph.add_edge("await_approval", "execute_actions")
    graph.add_edge("execute_actions", END)
    return graph.compile(checkpointer=checkpointer)


def initial_state(
    objective: str,
    *,
    limits: RunLimits | None = None,
    profile: str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    return {
        "run_id": run_id or uuid.uuid4().hex,
        "session_id": session_id,
        "recalled": None,
        "objective": objective,
        "profile": profile,
        "limits": limits or RunLimits(),
        "tasks": {},
        "results": {},
        "sources": {},
        "usage": UsageDelta(),
        "tainted": False,
        "round": 0,
        "status": RunStatus.RUNNING,
        "clarification": None,
        "clarification_asked": False,
        "stop_reason": None,
        "evaluation": None,
    }


def checkpoint_types() -> list[type]:
    """Every class that can appear in a checkpoint: the state module's models and enums, and the limits."""
    found: list[type] = [RunLimits]
    for _, obj in inspect.getmembers(state_module, inspect.isclass):
        if obj.__module__ == state_module.__name__ and issubclass(obj, (BaseModel, Enum)):
            found.append(obj)
    return found


def checkpoint_serde() -> JsonPlusSerializer:
    """Serializer with an explicit allowlist: only our state types (plus LangGraph's safe set) load.

    LangGraph's default permissive mode is being phased out; an explicit list also means a type missing
    from it fails loudly in tests instead of silently deserialising to something else.
    """
    return JsonPlusSerializer(allowed_msgpack_modules=checkpoint_types())


def run_config(run_id: str, limits: RunLimits) -> RunnableConfig:
    return {"configurable": {"thread_id": run_id}, "recursion_limit": limits.recursion_limit}
