"""Task Understanding: objective → TaskSpec, with an optional human clarification round.

Clarification lives in its own node because LangGraph re-runs an interrupted node from the start on
resume: keeping the LLM call out of the interrupting node means it is never repeated.
"""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from app.core.logging import get_logger
from app.llm.errors import StructuredOutputError
from app.llm.types import Message
from app.llm.usage import UsageTracker
from app.orchestration import prompts
from app.orchestration.budgets import RunLimits
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.common import emit, limits_of, structured_call, usage_delta
from app.orchestration.state import ResearchState, TaskSpec

log = get_logger(__name__)


def _dedupe(items: list[str], cap: int) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            out.append(cleaned)
    return out[:cap]


def normalise_spec(spec: TaskSpec, objective: str, limits: RunLimits, *, clarified: bool) -> TaskSpec:
    """Deterministic clean-up of the model's interpretation."""
    entities = _dedupe(spec.entities, limits.max_entities)
    discover = spec.discover_entities and not entities
    count = None
    if discover:
        count = min(max(spec.entity_count or 5, 1), limits.max_entities)
    return spec.model_copy(
        update={
            "goal": spec.goal.strip() or objective,
            "entities": entities,
            "discover_entities": discover,
            "entity_count": count,
            "entity_type": (spec.entity_type or "").strip() or None,
            "attributes": _dedupe(spec.attributes, 10),
            "constraints": _dedupe(spec.constraints, 10),
            "needs_clarification": spec.needs_clarification
            and bool(spec.clarification_questions)
            and limits.allow_clarification
            and not clarified,
            "clarification_questions": _dedupe(spec.clarification_questions, 3),
        }
    )


def make_understand(deps: GraphDeps) -> Any:
    async def understand(state: ResearchState) -> dict[str, Any]:
        usage = UsageTracker()
        objective = state["objective"]
        clarification = state.get("clarification")
        request = f"Request:\n{objective}"
        if clarification:
            request += f"\n\nClarification from the user:\n{clarification}"
        try:
            spec = await structured_call(
                deps,
                state,
                [Message.system(prompts.UNDERSTAND_SYSTEM), Message.user(request)],
                TaskSpec,
                role="plan",
                node="understand",
                usage=usage,
            )
        except StructuredOutputError as exc:
            log.warning("understand.fallback", error=str(exc))
            spec = TaskSpec(goal=objective)
        spec = normalise_spec(
            spec, objective, limits_of(state), clarified=bool(state.get("clarification_asked"))
        )
        emit(deps, state, "task_spec", spec=spec.model_dump())
        return {"task_spec": spec, "usage": usage_delta(usage)}

    return understand


def route_after_understand(state: ResearchState) -> str:
    return "clarify" if state["task_spec"].needs_clarification else "plan"


def make_clarify(deps: GraphDeps) -> Any:
    async def clarify(state: ResearchState) -> dict[str, Any]:
        questions = state["task_spec"].clarification_questions
        emit(deps, state, "clarification_requested", questions=questions)
        # Pauses the run; resumed with Command(resume=<answer>). Nothing above has side effects
        # except the event, which is safe to emit twice.
        answer = interrupt({"type": "clarification", "questions": questions})
        return {"clarification": str(answer).strip(), "clarification_asked": True}

    return clarify
