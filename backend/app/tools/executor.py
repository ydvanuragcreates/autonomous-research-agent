"""ToolExecutor: the single choke point through which every tool call runs.

Pipeline: resolve → task allowlist → argument check → schema validation → dedupe → budget →
policy/approval → write journal → invoke with timeout (+ retry for read tools on infrastructure
errors) → truncate → record.

Approval is never asked for here. A call that the policy says needs approval runs only if its exact
`(tool, arguments)` hash is in `ExecutionContext.approved`, which only the action stage fills after a
human decision (Phase 6). Everything else that needs approval is refused, so a model steered by
injected content cannot get a write through, nor even raise an approval request.

Side-effecting calls are journalled: a `started` record is written before the tool runs. A later
identical call in the same run (e.g. after a crash) finds that record and is not repeated: a finished
attempt is reported, an attempt without a result is reported as "outcome unknown" (§6.4).

Errors are returned as `ToolResult(is_error=True)` so the model can correct itself; the executor
only raises for programming errors.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.core.tracing import traced_tool_call
from app.llm.types import ToolCall
from app.tools.base import PermissionLevel, ToolDescriptor, ToolInfrastructureError, ToolResult
from app.tools.cache import MemoryToolCache, ToolResultCache
from app.tools.policy import PolicyDecision, ToolPolicy
from app.tools.registry import ToolRegistry

log = get_logger(__name__)


class InvocationStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # tool ran and reported an error, or raised
    INVALID = "invalid"  # unknown tool / bad arguments; never invoked
    REJECTED = "rejected"  # policy, approval or budget refused it; never invoked
    CACHED = "cached"  # identical call already made in this run
    TIMEOUT = "timeout"
    STARTED = "started"  # side-effecting call about to run (journal entry; replaced by the outcome)
    OUTCOME_UNKNOWN = "outcome_unknown"  # an earlier attempt started but recorded no result


# Statuses of a side-effecting call that mean "it may have had its effect": never run it again.
ATTEMPTED = frozenset(
    {
        InvocationStatus.STARTED,
        InvocationStatus.SUCCEEDED,
        InvocationStatus.FAILED,
        InvocationStatus.TIMEOUT,
        InvocationStatus.OUTCOME_UNKNOWN,
    }
)


class ToolInvocationRecord(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    run_id: str
    tool: str
    arguments: dict[str, Any]
    args_hash: str
    permission: PermissionLevel | None
    status: InvocationStatus
    attempts: int = 0
    duration_ms: int = 0
    error: str | None = None
    result_preview: str = ""
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class InvocationJournal(Protocol):
    """Persists invocation records (Postgres `tool_invocations`); upserts by record id."""

    async def record_invocation(self, record: ToolInvocationRecord, task_id: str | None) -> None: ...

    async def find_invocations(self, run_id: str, args_hash: str) -> list[ToolInvocationRecord]: ...


@dataclass
class ToolBudget:
    """Run-wide tool-call allowance, shared by every task (including parallel ones) in a run."""

    max_calls: int
    used: int = 0


@dataclass
class ExecutionContext:
    """Per-caller view of a run: own invocation log and taint flag; budget and cache may be shared."""

    run_id: str
    max_tool_calls: int = 0
    tainted: bool = False
    cache: ToolResultCache = field(default_factory=MemoryToolCache)
    task_id: str | None = None
    invocations: list[ToolInvocationRecord] = field(default_factory=list)
    budget: ToolBudget | None = None
    # Tools offered to this caller. A call to any other tool is refused, even if the registry has it:
    # a model can name tools it was never shown (e.g. after reading injected instructions).
    allowed_tools: frozenset[str] | None = None
    # Hashes of calls a human approved (action stage only). Nothing else that needs approval runs.
    approved: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.budget is None:
            self.budget = ToolBudget(max_calls=self.max_tool_calls)
        self.max_tool_calls = self.budget.max_calls

    @property
    def tool_calls_used(self) -> int:
        assert self.budget is not None
        return self.budget.used

    @tool_calls_used.setter
    def tool_calls_used(self, value: int) -> None:
        assert self.budget is not None
        self.budget.used = value


def args_hash(tool: str, arguments: dict[str, Any]) -> str:
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{tool}\x00{canonical}".encode()).hexdigest()[:32]


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        policy: ToolPolicy,
        *,
        default_timeout_s: float = 30.0,
        max_retries: int = 2,
        retry_backoff_s: float = 0.5,
        max_result_chars: int = 20_000,
        journal: InvocationJournal | None = None,
    ) -> None:
        self.registry = registry
        self.policy = policy
        self.default_timeout_s = default_timeout_s
        self.max_retries = max_retries
        self.retry_backoff_s = retry_backoff_s
        self.max_result_chars = max_result_chars
        self.journal = journal

    async def execute(self, call: ToolCall, ctx: ExecutionContext) -> ToolResult:
        before = len(ctx.invocations)
        result: ToolResult = await traced_tool_call(self._execute, call, ctx)
        if len(ctx.invocations) > before:
            await self._journal(ctx.invocations[-1], ctx.task_id)
        return result

    async def _journal(self, record: ToolInvocationRecord, task_id: str | None) -> bool:
        if self.journal is None:
            return True
        try:
            await self.journal.record_invocation(record, task_id)
            return True
        except Exception as exc:
            log.warning("tool.record_failed", error=type(exc).__name__)
            return False

    async def _execute(self, call: ToolCall, ctx: ExecutionContext) -> ToolResult:
        h = args_hash(call.name, call.arguments)
        handle = self.registry.get(call.name)

        def finish(
            status: InvocationStatus,
            result: ToolResult,
            *,
            permission: PermissionLevel | None = None,
            attempts: int = 0,
            duration_ms: int = 0,
            error: str | None = None,
            record_id: str | None = None,
        ) -> ToolResult:
            record = ToolInvocationRecord(
                **({"id": record_id} if record_id else {}),
                run_id=ctx.run_id,
                tool=call.name,
                arguments=call.arguments,
                args_hash=h,
                permission=permission,
                status=status,
                attempts=attempts,
                duration_ms=duration_ms,
                error=error,
                result_preview=result.content[:500],
            )
            ctx.invocations.append(record)
            log.info(
                "tool.invocation",
                tool=call.name,
                status=status.value,
                attempts=attempts,
                duration_ms=duration_ms,
                error=error,
            )
            return result

        offered = ctx.allowed_tools
        if handle is None or (offered is not None and call.name not in offered):
            names = (
                sorted(offered)
                if offered is not None
                else [t.descriptor.qualified_name for t in self.registry.usable()]
            )
            msg = f"Unknown tool '{call.name}'. Available tools: {', '.join(names) or 'none'}."
            status = InvocationStatus.INVALID if handle is None else InvocationStatus.REJECTED
            return finish(status, ToolResult(content=msg, is_error=True), error=msg)

        d = handle.descriptor
        if call.arguments_error:
            msg = f"Invalid arguments for '{call.name}': {call.arguments_error}"
            return finish(
                InvocationStatus.INVALID,
                ToolResult(content=msg, is_error=True),
                permission=d.permission,
                error=msg,
            )

        errors = sorted(
            Draft202012Validator(d.input_schema).iter_errors(call.arguments), key=lambda e: list(e.path)
        )
        if errors:
            details = "; ".join(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errors[:5])
            msg = f"Invalid arguments for '{call.name}': {details}"
            return finish(
                InvocationStatus.INVALID,
                ToolResult(content=msg, is_error=True),
                permission=d.permission,
                error=msg,
            )

        cached = await ctx.cache.get(h)
        if cached is not None:
            note = ToolResult(
                content=f"[Identical call already made in this run; reusing its result.]\n{cached.content}",
                is_error=cached.is_error,
                structured=cached.structured,
                truncated=cached.truncated,
            )
            return finish(InvocationStatus.CACHED, note, permission=d.permission)

        if ctx.tool_calls_used >= ctx.max_tool_calls:
            msg = f"Tool-call budget exhausted ({ctx.max_tool_calls} calls). Answer with what you have."
            return finish(
                InvocationStatus.REJECTED,
                ToolResult(content=msg, is_error=True),
                permission=d.permission,
                error="budget",
            )

        decision = self.policy.evaluate(d, tainted=ctx.tainted)
        rejection = self._check_policy(decision, d, approved=h in ctx.approved)
        if rejection is not None:
            return finish(
                InvocationStatus.REJECTED,
                ToolResult(content=rejection, is_error=True),
                permission=d.permission,
                error=rejection,
            )

        record_id: str | None = None
        if d.permission is not PermissionLevel.READ:
            prior = await self._prior_attempt(ctx.run_id, h)
            if prior is not None:
                if prior.status is InvocationStatus.STARTED:
                    msg = (
                        f"An earlier attempt of this '{d.qualified_name}' call started but its outcome was "
                        "never recorded. It was not repeated; check the target system."
                    )
                    return finish(
                        InvocationStatus.OUTCOME_UNKNOWN,
                        ToolResult(content=msg, is_error=True),
                        permission=d.permission,
                        error=msg,
                    )
                note = ToolResult(
                    content=f"[This call was already made in this run ({prior.status.value}); not repeated.]\n"
                    + prior.result_preview,
                    is_error=prior.status is not InvocationStatus.SUCCEEDED,
                )
                return finish(InvocationStatus.CACHED, note, permission=d.permission)
            started = ToolInvocationRecord(
                run_id=ctx.run_id,
                tool=call.name,
                arguments=call.arguments,
                args_hash=h,
                permission=d.permission,
                status=InvocationStatus.STARTED,
            )
            if not await self._journal(started, ctx.task_id):
                msg = f"Tool '{d.qualified_name}' was not run: its execution could not be journalled."
                return finish(
                    InvocationStatus.REJECTED,
                    ToolResult(content=msg, is_error=True),
                    permission=d.permission,
                    error=msg,
                )
            record_id = started.id

        ctx.tool_calls_used += 1
        result, status, attempts, duration_ms, error = await self._invoke(handle.invoke, d, call)
        result = self._truncate(result)

        if status is InvocationStatus.SUCCEEDED and d.permission is PermissionLevel.READ:
            await ctx.cache.put(h, result)
        if not d.trusted_output and status is InvocationStatus.SUCCEEDED:
            ctx.tainted = True
        return finish(
            status,
            result,
            permission=d.permission,
            attempts=attempts,
            duration_ms=duration_ms,
            error=error,
            record_id=record_id,
        )

    async def _prior_attempt(self, run_id: str, h: str) -> ToolInvocationRecord | None:
        if self.journal is None:
            return None
        records = await self.journal.find_invocations(run_id, h)
        attempted = [r for r in records if r.status in ATTEMPTED]
        if not attempted:
            return None
        # A finished outcome outranks a leftover `started` entry for the same call.
        finished = [r for r in attempted if r.status is not InvocationStatus.STARTED]
        return (finished or attempted)[-1]

    @staticmethod
    def _check_policy(decision: PolicyDecision, d: ToolDescriptor, *, approved: bool) -> str | None:
        if not decision.allowed:
            return f"Tool '{d.qualified_name}' is not permitted: {decision.reason}."
        if not decision.requires_approval or approved:
            return None
        return (
            f"Tool '{d.qualified_name}' requires human approval ({decision.reason}). Approval is only "
            "requested for actions the user asked for, so this call was refused. Do not retry it."
        )

    async def _invoke(
        self, invoke: Any, d: ToolDescriptor, call: ToolCall
    ) -> tuple[ToolResult, InvocationStatus, int, int, str | None]:
        timeout = d.timeout_s or self.default_timeout_s
        # Never auto-retry side-effecting tools: a retry could repeat the side effect.
        max_attempts = 1 + (self.max_retries if d.permission is PermissionLevel.READ else 0)
        started = time.perf_counter()
        attempt = 0
        while True:
            attempt += 1
            try:
                async with asyncio.timeout(timeout):
                    result: ToolResult = await invoke(call.arguments)
                status = InvocationStatus.FAILED if result.is_error else InvocationStatus.SUCCEEDED
                return result, status, attempt, _ms(started), None
            except TimeoutError:
                if attempt < max_attempts:
                    continue
                msg = f"Tool '{d.qualified_name}' timed out after {timeout:.0f}s."
                return (
                    ToolResult(content=msg, is_error=True),
                    InvocationStatus.TIMEOUT,
                    attempt,
                    _ms(started),
                    msg,
                )
            except ToolInfrastructureError as exc:
                if attempt < max_attempts:
                    await asyncio.sleep(self.retry_backoff_s * 2 ** (attempt - 1))
                    continue
                msg = f"Tool '{d.qualified_name}' is unreachable: {exc}"
                return (
                    ToolResult(content=msg, is_error=True),
                    InvocationStatus.FAILED,
                    attempt,
                    _ms(started),
                    msg,
                )
            except Exception as exc:  # tool bug or bad input it didn't validate; report, don't crash
                log.exception("tool.unhandled_error", tool=d.qualified_name)
                msg = f"Tool '{d.qualified_name}' failed: {type(exc).__name__}: {exc}"
                return (
                    ToolResult(content=msg, is_error=True),
                    InvocationStatus.FAILED,
                    attempt,
                    _ms(started),
                    msg,
                )

    def _truncate(self, result: ToolResult) -> ToolResult:
        if len(result.content) <= self.max_result_chars:
            return result
        return result.model_copy(
            update={
                "content": result.content[: self.max_result_chars] + "\n[…output truncated]",
                "truncated": True,
            }
        )


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
