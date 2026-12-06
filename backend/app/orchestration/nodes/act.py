"""Action stage (Phase 6): carry out what the user asked to be *done* with the research, with approval.

report ─┬→ propose_actions ─┬→ await_approval → execute_actions → END
        │                   └→ execute_actions → END       (nothing to approve)
        └→ END                                               (no actions requested)

Security properties (architecture §11):
- Actions come only from `TaskSpec.actions`, which `understand` derives from the user's objective alone.
  Web content never reaches that node, so an injected page cannot create an action request.
- Only side-effecting (`write`/`destructive`) tools the policy allows are offered here, and research
  tasks are never offered them (see nodes/research.py).
- Every proposed call needs a human decision. The proposal is stored in the checkpoint before the
  interrupt, so the LLM call is never repeated on resume, and the reviewer approves an exact call:
  the executor runs only the approved `(tool, arguments)` hash.
- Execution is journalled by the ToolExecutor: after a crash, a call that started but recorded no result
  is reported as "outcome unknown" and not retried.

`{{report}}` as a string argument value stands for the final report's Markdown, so a small model can
"save the report" without copying it into the call. The reviewer sees the placeholder and its length.
"""

from __future__ import annotations

import hashlib
from typing import Any

from jsonschema import Draft202012Validator
from langgraph.graph import END
from langgraph.types import interrupt

from app.core.logging import get_logger, redact
from app.llm.errors import LLMError
from app.llm.types import Message, ToolCall
from app.llm.usage import UsageTracker
from app.orchestration import prompts
from app.orchestration.deps import GraphDeps
from app.orchestration.nodes.common import bullet, clip, emit, limits_of, usage_delta
from app.orchestration.state import ActionProposal, ActionStatus, Report, ResearchState, UsageDelta
from app.tools.base import PermissionLevel, ToolDescriptor
from app.tools.executor import ExecutionContext, InvocationStatus, args_hash

log = get_logger(__name__)

REPORT_PLACEHOLDER = "{{report}}"
MAX_REPORT_CONTEXT = 3000


def approval_id(run_id: str, proposal_id: str, h: str) -> str:
    """Deterministic, so re-running the approval node finds the same approval rows (idempotency key)."""
    return hashlib.sha256(f"{run_id}|{proposal_id}|{h}".encode()).hexdigest()[:32]


def action_tools(deps: GraphDeps, *, tainted: bool) -> list[ToolDescriptor]:
    """Side-effecting tools the policy allows (they all need approval)."""
    tools = []
    for handle in deps.registry.usable():
        d = handle.descriptor
        if d.permission is PermissionLevel.READ:
            continue
        if deps.executor.policy.evaluate(d, tainted=tainted).allowed:
            tools.append(d)
    return tools


def substitute(arguments: dict[str, Any], report: Report | None) -> dict[str, Any]:
    markdown = report.markdown if report is not None else ""
    return {k: (markdown if v == REPORT_PLACEHOLDER else v) for k, v in arguments.items()}


def display_arguments(arguments: dict[str, Any], report: Report | None) -> dict[str, Any]:
    """What the reviewer sees: sensitive keys masked, the placeholder explained."""
    shown: dict[str, Any] = redact(arguments)
    for key, value in arguments.items():
        if value == REPORT_PLACEHOLDER:
            size = len(report.markdown) if report is not None else 0
            shown[key] = f"{REPORT_PLACEHOLDER} (the final report, {size} characters of Markdown)"
    return shown


def route_after_report(state: ResearchState) -> str:
    spec = state.get("task_spec")
    return "propose_actions" if spec is not None and spec.actions else END


def route_after_proposal(state: ResearchState) -> str:
    pending = any(a.status is ActionStatus.PROPOSED for a in (state.get("actions") or {}).values())
    return "await_approval" if pending else "execute_actions"


def make_propose_actions(deps: GraphDeps) -> Any:
    async def propose_actions(state: ResearchState) -> dict[str, Any]:
        spec = state["task_spec"]
        run_id = state.get("run_id", "")
        report = state.get("report")
        tainted = bool(state.get("tainted"))
        tools = action_tools(deps, tainted=tainted)
        usage = UsageTracker()
        if not tools or deps.max_actions <= 0:
            emit(deps, state, "actions_unavailable", requested=spec.actions)
            return {"actions": {}}
        by_name = {d.qualified_name: d for d in tools}
        content = (
            f"Objective: {state.get('objective', '')}\n\nRequested actions:\n{bullet(spec.actions)}\n\n"
            f"The research report ({len(report.markdown) if report else 0} characters) begins:\n"
            f"<report_excerpt>\n{(report.markdown if report else '')[:MAX_REPORT_CONTEXT]}\n</report_excerpt>\n\n"
            f'To pass the complete report as a text argument, use exactly "{REPORT_PLACEHOLDER}".'
        )
        try:
            response = await deps.gateway.complete(
                [Message.system(prompts.ACTION_SYSTEM), Message.user(content)],
                tools=[d.to_spec() for d in tools],
                profile=state.get("profile"),
                role="act",
                usage=usage,
                node="propose_actions",
            )
            calls = response.tool_calls
        except LLMError as exc:
            log.warning("actions.propose_failed", error=str(exc))
            calls = []
        proposals: dict[str, ActionProposal] = {}
        request = "; ".join(spec.actions)
        for i, call in enumerate(calls[: deps.max_actions], start=1):
            pid = f"a{i}"
            d = by_name.get(call.name)
            h = args_hash(call.name, call.arguments)
            proposal = ActionProposal(
                id=pid,
                approval_id=approval_id(run_id, pid, h),
                tool=call.name,
                permission=d.permission.value if d else "unknown",
                arguments=call.arguments,
                args_hash=h,
                request=request,
            )
            error = _invalid(call, d)
            if error:
                proposal.status, proposal.reason = ActionStatus.FAILED, error
            proposals[pid] = proposal
        if not proposals:
            emit(deps, state, "actions_not_proposed", requested=spec.actions)
        else:
            emit(
                deps,
                state,
                "actions_proposed",
                actions=[{"id": p.id, "tool": p.tool, "status": p.status.value} for p in proposals.values()],
            )
        return {"actions": proposals, "usage": usage_delta(usage)}

    return propose_actions


def _invalid(call: ToolCall, d: ToolDescriptor | None) -> str | None:
    if d is None:
        return f"'{call.name}' is not an available action tool"
    if call.arguments_error:
        return f"invalid arguments: {call.arguments_error}"
    errors = list(Draft202012Validator(d.input_schema).iter_errors(call.arguments))
    return f"invalid arguments: {errors[0].message}" if errors else None


def make_await_approval(deps: GraphDeps) -> Any:
    async def await_approval(state: ResearchState) -> dict[str, Any]:
        # No side effects before the interrupt: this node re-runs from its start when resumed.
        actions = state.get("actions") or {}
        report = state.get("report")
        pending = [a for a in actions.values() if a.status is ActionStatus.PROPOSED]
        reason = (
            "write tool after reading external content" if state.get("tainted") else "side-effecting tool"
        )
        decisions = interrupt(
            {
                "type": "approval",
                "approvals": [
                    {
                        "id": a.approval_id,
                        "action_id": a.id,
                        "tool": a.tool,
                        "permission": a.permission,
                        "arguments": display_arguments(a.arguments, report),
                        "summary": clip(f"{a.tool}: {a.request}", 200),
                        "reason": reason,
                    }
                    for a in pending
                ],
            }
        )
        decided: dict[str, Any] = (
            (decisions or {}).get("decisions") or {} if isinstance(decisions, dict) else {}
        )
        updated: dict[str, ActionProposal] = {}
        for a in actions.values():
            if a.status is not ActionStatus.PROPOSED:
                updated[a.id] = a
                continue
            decision = decided.get(a.approval_id) or {}
            approved = decision.get("decision") == "approve"
            updated[a.id] = a.model_copy(
                update={
                    "status": ActionStatus.APPROVED if approved else ActionStatus.REJECTED,
                    "reason": decision.get("reason") or (None if approved else "not approved"),
                }
            )
        return {"actions": updated}

    return await_approval


def make_execute_actions(deps: GraphDeps) -> Any:
    async def execute_actions(state: ResearchState) -> dict[str, Any]:
        run_id = state.get("run_id", "")
        report = state.get("report")
        limits = limits_of(state)
        base = state.get("usage")
        resources = deps.resources(
            run_id, max_tool_calls=limits.max_tool_calls, used=base.tool_calls if base else 0
        )
        actions = dict(state.get("actions") or {})
        executed = 0
        for a in list(actions.values()):
            if a.status is not ActionStatus.APPROVED:
                continue
            arguments = substitute(a.arguments, report)
            call = ToolCall(id=f"action-{a.id}", name=a.tool, arguments=arguments)
            ctx = ExecutionContext(
                run_id=run_id,
                budget=resources.budget,
                cache=resources.cache,
                task_id="actions",
                tainted=bool(state.get("tainted")),
                allowed_tools=frozenset({a.tool}),
                approved=frozenset({args_hash(a.tool, arguments)}),
            )
            result = await deps.executor.execute(call, ctx)
            record = ctx.invocations[-1]
            status = {
                InvocationStatus.SUCCEEDED: ActionStatus.SUCCEEDED,
                InvocationStatus.OUTCOME_UNKNOWN: ActionStatus.OUTCOME_UNKNOWN,
            }.get(record.status, ActionStatus.FAILED)
            if record.status is InvocationStatus.CACHED:  # done before a restart; reuse its outcome
                status = ActionStatus.FAILED if result.is_error else ActionStatus.SUCCEEDED
            if record.status in {
                InvocationStatus.SUCCEEDED,
                InvocationStatus.FAILED,
                InvocationStatus.TIMEOUT,
            }:
                executed += 1
            actions[a.id] = a.model_copy(
                update={
                    "status": status,
                    "reason": record.error if status is not ActionStatus.SUCCEEDED else a.reason,
                    "result_preview": result.content[:500],
                }
            )
            emit(deps, state, "action_executed", action_id=a.id, tool=a.tool, status=status.value)
            await deps.audit(
                "agent",
                "action.executed",
                run_id,
                {"tool": a.tool, "status": status.value, "approval_id": a.approval_id},
            )
        update: dict[str, Any] = {"actions": actions}
        if report is not None:
            update["report"] = report.model_copy(
                update={"markdown": report.markdown.rstrip("\n") + "\n\n" + actions_section(state, actions)}
            )
        if executed:
            update["usage"] = UsageDelta(tool_calls=executed)
        return update

    return execute_actions


def actions_section(state: ResearchState, actions: dict[str, ActionProposal]) -> str:
    spec = state.get("task_spec")
    lines = ["## Actions", ""]
    if spec is not None and spec.actions:
        lines.append("Requested: " + "; ".join(spec.actions))
        lines.append("")
    if not actions:
        lines.append("- No action was carried out: no approved action tool could perform the request.")
    for a in actions.values():
        detail = f" ({a.reason})" if a.reason and a.status is not ActionStatus.SUCCEEDED else ""
        lines.append(f"- `{a.tool}`: {a.status.value.replace('_', ' ')}{detail}")
    return "\n".join(lines) + "\n"
