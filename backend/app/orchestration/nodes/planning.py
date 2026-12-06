"""Planning: initial plan (LLM + deterministic validation), scheduling, and deterministic re-planning.

- `plan`: the LLM proposes tasks; code validates ids, dependencies (unknown and cyclic edges are
  dropped), enforces the discovery rule and caps; a deterministic fallback plan is used if the model
  fails.
- `schedule`: marks tasks blocked by failed dependencies, checks budgets, and fans out ready tasks in
  parallel with `Send`.
- `replan`: expands discovered entities into one research task each, or turns evaluation gaps into
  new tasks (and retries failed tasks once). No LLM call: this is bookkeeping that must not go wrong.
"""

from __future__ import annotations

import re
import time
from typing import Any

from langgraph.types import Send

from app.core.logging import get_logger
from app.llm.errors import StructuredOutputError
from app.llm.types import Message
from app.llm.usage import UsageTracker
from app.orchestration import prompts
from app.orchestration.budgets import RunLimits, budget_exceeded
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.common import bullet, clip, emit, limits_of, structured_call, usage_delta
from app.orchestration.state import (
    Gap,
    PlannedTask,
    PlanOutput,
    PlanTask,
    ResearchState,
    TaskKind,
    TaskSpec,
    TaskStatus,
)

log = get_logger(__name__)

TERMINAL = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.BLOCKED}
_SLUG = re.compile(r"[^a-z0-9]+")


def slug(text: str, max_len: int = 24) -> str:
    return _SLUG.sub("-", text.lower()).strip("-")[:max_len] or "x"


# ---- plan construction -------------------------------------------------------------------------


def _break_cycles(tasks: dict[str, PlanTask]) -> dict[str, PlanTask]:
    """Drop dependency edges that close a cycle (depth-first, deterministic order)."""
    state: dict[str, int] = {}  # 0 = visiting, 1 = done
    fixed = {k: t.model_copy(update={"depends_on": list(t.depends_on)}) for k, t in tasks.items()}

    def visit(task_id: str) -> None:
        state[task_id] = 0
        task = fixed[task_id]
        kept = []
        for dep in task.depends_on:
            if state.get(dep) == 0:
                log.warning("plan.cycle_edge_dropped", task=task_id, dependency=dep)
                continue
            if dep in fixed and dep not in state:
                visit(dep)
            kept.append(dep)
        task.depends_on = kept
        state[task_id] = 1

    for task_id in sorted(fixed):
        if task_id not in state:
            visit(task_id)
    return fixed


def build_plan(
    planned: list[PlannedTask], spec: TaskSpec, *, round_: int, existing: set[str], limits: RunLimits
) -> dict[str, PlanTask]:
    id_map: dict[str, str] = {}
    tasks: dict[str, PlanTask] = {}
    for item in planned:
        if len(tasks) >= limits.max_tasks_per_plan:
            break
        internal = f"r{round_}-{slug(item.id, 12)}"
        if internal in tasks or internal in existing or not item.question.strip():
            continue
        id_map[item.id] = internal
        kind = TaskKind(item.kind)
        if kind is TaskKind.DISCOVER and not spec.discover_entities:
            kind = TaskKind.RESEARCH  # nothing to discover: entities are known
        tasks[internal] = PlanTask(
            id=internal,
            title=item.title.strip() or item.question[:60],
            kind=kind,
            question=item.question.strip(),
            round=round_,
        )
    for item in planned:
        mapped = id_map.get(item.id)
        if mapped is None:
            continue
        internal = mapped
        deps = [id_map[d] for d in item.depends_on if d in id_map and id_map[d] != internal]
        tasks[internal].depends_on = list(dict.fromkeys(deps))

    discover_ids = [t.id for t in tasks.values() if t.kind is TaskKind.DISCOVER]
    if spec.discover_entities and not discover_ids:
        discover = _discover_task(spec, round_)
        tasks = {discover.id: discover, **tasks}
        discover_ids = [discover.id]
    if spec.discover_entities:
        # Keep a single discovery task; research tasks don't depend on it (entity tasks are added
        # after discovery), but analysis waits for it.
        for extra in discover_ids[1:]:
            tasks.pop(extra)
        for task in tasks.values():
            task.depends_on = [d for d in task.depends_on if d in tasks]
            if task.kind is TaskKind.ANALYZE and discover_ids[0] not in task.depends_on:
                task.depends_on.append(discover_ids[0])
    return _break_cycles(tasks)


def _discover_task(spec: TaskSpec, round_: int) -> PlanTask:
    what = spec.entity_type or "relevant entities"
    count = spec.entity_count or 5
    return PlanTask(
        id=f"r{round_}-discover",
        title=f"Identify the top {count} {what}",
        kind=TaskKind.DISCOVER,
        question=f"Which are the top {count} {what} for: {spec.goal}? Use recent, credible sources.",
        round=round_,
    )


def fallback_plan(spec: TaskSpec, round_: int) -> dict[str, PlanTask]:
    attributes = ", ".join(spec.attributes)
    if spec.discover_entities:
        discover = _discover_task(spec, round_)
        analyze = PlanTask(
            id=f"r{round_}-analyze",
            title="Compare and synthesise",
            kind=TaskKind.ANALYZE,
            question=f"Compare the findings and answer: {spec.goal}",
            depends_on=[discover.id],
            round=round_,
        )
        return {discover.id: discover, analyze.id: analyze}
    tasks: dict[str, PlanTask] = {}
    for entity in spec.entities:
        task = PlanTask(
            id=f"r{round_}-ent-{slug(entity)}",
            title=f"Research {entity}",
            kind=TaskKind.RESEARCH,
            question=f"{entity}: {attributes or spec.goal}",
            round=round_,
            entity=entity,
        )
        tasks[task.id] = task
    if len(tasks) > 1:
        analyze = PlanTask(
            id=f"r{round_}-analyze",
            title="Compare and synthesise",
            kind=TaskKind.ANALYZE,
            question=f"Compare the findings and answer: {spec.goal}",
            depends_on=list(tasks),
            round=round_,
        )
        tasks[analyze.id] = analyze
    if not tasks:
        task = PlanTask(
            id=f"r{round_}-main",
            title="Research the objective",
            kind=TaskKind.RESEARCH,
            question=spec.goal,
            round=round_,
        )
        tasks[task.id] = task
    return tasks


def _spec_summary(spec: TaskSpec) -> str:
    lines = [f"Goal: {spec.goal}", f"Deliverable: {spec.deliverable}"]
    if spec.entities:
        lines.append(f"Known entities: {', '.join(spec.entities)}")
    if spec.discover_entities:
        lines.append(
            f"Entities must be discovered first: top {spec.entity_count} {spec.entity_type or 'entities'}"
        )
    lines.append(f"Attributes:\n{bullet(spec.attributes)}")
    if spec.constraints:
        lines.append(f"Constraints:\n{bullet(spec.constraints)}")
    return "\n".join(lines)


def gap_task(gap: Gap, task_id: str, round_: int) -> PlanTask:
    title = f"Find {gap.attribute}: {gap.subject}" if gap.subject and gap.attribute else gap.question
    return PlanTask(
        id=task_id,
        title=clip(title, 80),
        kind=TaskKind.RESEARCH,
        question=gap.question,
        round=round_,
        entity=gap.subject,
        attribute=gap.attribute,
    )


def follow_up_plan(deps: GraphDeps, state: ResearchState) -> dict[str, PlanTask] | None:
    """For a follow-up run whose matrix is already partly covered by recalled findings, research only
    the open cells. None: not applicable (no recall, or no entity x attribute matrix)."""
    from app.orchestration.nodes.evaluate import coverage_gaps, current_coverage  # avoid import cycle

    if not state.get("recalled"):
        return None
    coverage = current_coverage(deps, state)
    if coverage is None:
        return None
    limits = limits_of(state)
    gaps = coverage_gaps(coverage, {}, limit=limits.max_tasks_per_plan)
    return {f"r1-gap{i}": gap_task(gap, f"r1-gap{i}", 1) for i, gap in enumerate(gaps, start=1)}


def make_plan(deps: GraphDeps) -> Any:
    async def plan(state: ResearchState) -> dict[str, Any]:
        usage = UsageTracker()
        spec = state["task_spec"]
        limits = limits_of(state)
        follow_up = follow_up_plan(deps, state)
        if follow_up is not None:
            emit(
                deps,
                state,
                "plan_created",
                tasks=[t.model_dump() for t in follow_up.values()],
                follow_up=True,
            )
            return {
                "tasks": follow_up,
                "round": 1,
                "entities": spec.entities,
                "entities_expanded": True,
                "started_at": time.time(),
            }
        tasks: dict[str, PlanTask] = {}
        try:
            output = await structured_call(
                deps,
                state,
                [
                    Message.system(prompts.PLAN_SYSTEM.format(max_tasks=limits.max_tasks_per_plan)),
                    Message.user(_spec_summary(spec)),
                ],
                PlanOutput,
                role="plan",
                node="plan",
                usage=usage,
            )
            tasks = build_plan(output.tasks, spec, round_=1, existing=set(), limits=limits)
        except StructuredOutputError as exc:
            log.warning("plan.llm_failed", error=str(exc))
        if not tasks:
            tasks = fallback_plan(spec, 1)
            emit(deps, state, "plan_fallback", reason="planner produced no usable tasks")
        emit(deps, state, "plan_created", tasks=[t.model_dump() for t in tasks.values()])
        return {
            "tasks": tasks,
            "round": 1,
            "entities": spec.entities,
            "entities_expanded": not spec.discover_entities,
            "started_at": time.time(),
            "usage": usage_delta(usage),
        }

    return plan


# ---- scheduling --------------------------------------------------------------------------------


def needs_expansion(state: ResearchState) -> bool:
    spec = state.get("task_spec")
    if spec is None or not spec.discover_entities or state.get("entities_expanded"):
        return False
    discover = [t for t in state.get("tasks", {}).values() if t.kind is TaskKind.DISCOVER]
    return bool(discover) and all(t.status in TERMINAL for t in discover)


def ready_tasks(state: ResearchState) -> list[PlanTask]:
    tasks = state.get("tasks", {})
    ready = [
        t
        for t in tasks.values()
        if t.status is TaskStatus.PENDING
        and all(tasks[d].status is TaskStatus.DONE for d in t.depends_on if d in tasks)
    ]
    return sorted(ready, key=lambda t: (t.round, t.id))


def make_schedule(deps: GraphDeps) -> Any:
    async def schedule(state: ResearchState) -> dict[str, Any]:
        tasks = state.get("tasks", {})
        updates: dict[str, PlanTask] = {}
        changed = True
        current = dict(tasks)
        while changed:  # propagate blocking through chains of dependencies
            changed = False
            for task in current.values():
                if task.status is TaskStatus.PENDING and any(
                    current[d].status in (TaskStatus.FAILED, TaskStatus.BLOCKED)
                    for d in task.depends_on
                    if d in current
                ):
                    blocked = task.model_copy(
                        update={"status": TaskStatus.BLOCKED, "error": "a dependency failed"}
                    )
                    current[task.id] = updates[task.id] = blocked
                    changed = True
        result: dict[str, Any] = {"tasks": updates} if updates else {}
        if not state.get("stop_reason"):
            reason = budget_exceeded(state, limits_of(state))
            if reason:
                emit(deps, state, "budget_exhausted", reason=reason)
                result["stop_reason"] = reason
        return result

    return schedule


def route_schedule(state: ResearchState) -> list[Send] | str:
    if state.get("stop_reason"):
        return "report"
    if needs_expansion(state):
        return "replan"
    ready = ready_tasks(state)[: limits_of(state).max_parallel_tasks]
    if not ready:
        return "evaluate"
    results = state.get("results", {})
    tasks = state.get("tasks", {})
    sends = []
    for task in ready:
        dependency_notes = {
            d: (tasks[d].title, results[d].notes) for d in task.depends_on if d in results and d in tasks
        }
        dependency_findings = [
            f for f in state.get("findings", {}).values() if f.verified and f.task_id in task.depends_on
        ]
        sends.append(
            Send(
                "research_task",
                {
                    "task": task,
                    "run_id": state.get("run_id", ""),
                    "objective": state.get("objective", ""),
                    "task_spec": state.get("task_spec"),
                    "profile": state.get("profile"),
                    "limits": state.get("limits"),
                    "usage": state.get("usage"),
                    "started_at": state.get("started_at"),
                    "tainted": state.get("tainted", False),
                    "dependency_notes": dependency_notes,
                    "dependency_findings": dependency_findings,
                    "entities": state.get("entities", []),
                },
            )
        )
    return sends


# ---- re-planning --------------------------------------------------------------------------------


def make_replan(deps: GraphDeps) -> Any:
    async def replan(state: ResearchState) -> dict[str, Any]:
        if needs_expansion(state):
            return _expand_entities(deps, state)
        return _fill_gaps(deps, state)

    return replan


def _expand_entities(deps: GraphDeps, state: ResearchState) -> dict[str, Any]:
    spec = state["task_spec"]
    limits = limits_of(state)
    tasks = state.get("tasks", {})
    results = state.get("results", {})
    found: list[str] = []
    for task in tasks.values():
        if task.kind is TaskKind.DISCOVER and task.id in results:
            found.extend(results[task.id].entities)
    entities = list(dict.fromkeys(e.strip() for e in found if e.strip()))
    entities = entities[: min(spec.entity_count or limits.max_entities, limits.max_entities)]
    room = max(limits.max_total_tasks - len(tasks), 0)
    entities = entities[:room]

    attributes = ", ".join(spec.attributes) or spec.goal
    new: dict[str, PlanTask] = {}
    round_ = state.get("round", 1)
    for entity in entities:
        task_id = f"r{round_}-ent-{slug(entity)}"
        if task_id in tasks or task_id in new:
            continue
        new[task_id] = PlanTask(
            id=task_id,
            title=f"Research {entity}",
            kind=TaskKind.RESEARCH,
            question=f"{entity}: {attributes}",
            round=round_,
            entity=entity,
        )
    discover_ids = {t.id for t in tasks.values() if t.kind is TaskKind.DISCOVER}
    updated: dict[str, PlanTask] = {}
    for task in tasks.values():
        if task.status is TaskStatus.PENDING and discover_ids & set(task.depends_on):
            updated[task.id] = task.model_copy(update={"depends_on": [*task.depends_on, *new]})
    if not entities:
        emit(deps, state, "discovery_empty", reason="no entities could be identified")
    emit(deps, state, "plan_expanded", entities=entities, tasks=list(new))
    return {"tasks": {**updated, **new}, "entities": entities, "entities_expanded": True}


def _fill_gaps(deps: GraphDeps, state: ResearchState) -> dict[str, Any]:
    limits = limits_of(state)
    tasks = state.get("tasks", {})
    evaluation = state.get("evaluation")
    round_ = state.get("round", 1) + 1
    updates: dict[str, PlanTask] = {}

    # Retry failed tasks once, and unblock tasks that only waited on them.
    for task in tasks.values():
        if task.status is TaskStatus.FAILED and task.attempts < 2:
            updates[task.id] = task.model_copy(update={"status": TaskStatus.PENDING, "error": None})
    retried = set(updates)
    for task in tasks.values():
        if task.status is TaskStatus.BLOCKED and retried & set(task.depends_on):
            updates[task.id] = task.model_copy(update={"status": TaskStatus.PENDING, "error": None})

    room = max(limits.max_total_tasks - len(tasks), 0)
    known_questions = {t.question.strip().lower() for t in tasks.values()}
    for i, gap in enumerate((evaluation.gaps if evaluation else [])[:room], start=1):
        if gap.question.strip().lower() in known_questions:
            continue
        task_id = f"r{round_}-gap{i}"
        updates[task_id] = gap_task(gap, task_id, round_)
    emit(deps, state, "plan_extended", round=round_, tasks=sorted(updates))
    return {"tasks": updates, "round": round_}
