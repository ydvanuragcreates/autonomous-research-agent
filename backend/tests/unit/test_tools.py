from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.llm.types import ToolCall
from app.tools.base import (
    PermissionLevel,
    ToolDescriptor,
    ToolHandle,
    ToolInfrastructureError,
    ToolResult,
    qualify,
)
from app.tools.executor import (
    ExecutionContext,
    InvocationStatus,
    ToolExecutor,
    ToolInvocationRecord,
    args_hash,
)
from app.tools.local.builtin import register_builtin_tools, safe_eval
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistrationError, ToolRegistry

SCHEMA = {
    "type": "object",
    "properties": {"q": {"type": "string"}},
    "required": ["q"],
    "additionalProperties": False,
}


def make_tool(
    name: str,
    invoke: Any,
    *,
    permission: PermissionLevel = PermissionLevel.READ,
    trusted: bool = True,
    timeout_s: float | None = None,
) -> ToolHandle:
    return ToolHandle(
        ToolDescriptor(
            qualified_name=name,
            server="test",
            name=name,
            description=name,
            input_schema=SCHEMA,
            permission=permission,
            source="local",
            trusted_output=trusted,
            timeout_s=timeout_s,
        ),
        invoke,
    )


def setup(
    *handles: ToolHandle, policy: ToolPolicy | None = None, **kw: Any
) -> tuple[ToolExecutor, ExecutionContext]:
    max_calls = kw.pop("max_calls", 10)
    registry = ToolRegistry()
    for h in handles:
        registry.register(h)
    executor = ToolExecutor(registry, policy or ToolPolicy(), retry_backoff_s=0, **kw)
    return executor, ExecutionContext(run_id="r", max_tool_calls=max_calls)


def call(name: str, **args: Any) -> ToolCall:
    return ToolCall(id="c", name=name, arguments=args)


async def ok(args: dict[str, Any]) -> ToolResult:
    return ToolResult(content=f"result for {args['q']}")


# ---- executor ------------------------------------------------------------------------------------


async def test_unknown_tool_and_invalid_arguments_are_reported_not_invoked() -> None:
    executor, ctx = setup(make_tool("search", ok))
    r1 = await executor.execute(call("nope"), ctx)
    r2 = await executor.execute(call("search", q=5), ctx)
    r3 = await executor.execute(ToolCall(id="c", name="search", arguments_error="not an object"), ctx)
    assert all(r.is_error for r in (r1, r2, r3))
    assert "Available tools: search" in r1.content
    assert "q: 5 is not of type 'string'" in r2.content
    assert [i.status for i in ctx.invocations] == [InvocationStatus.INVALID] * 3
    assert ctx.tool_calls_used == 0


async def test_identical_read_calls_are_deduplicated() -> None:
    count = 0

    async def counting(args: dict[str, Any]) -> ToolResult:
        nonlocal count
        count += 1
        return ToolResult(content="x")

    executor, ctx = setup(make_tool("search", counting))
    await executor.execute(call("search", q="a"), ctx)
    second = await executor.execute(call("search", q="a"), ctx)
    assert count == 1
    assert "already made" in second.content
    assert ctx.invocations[-1].status is InvocationStatus.CACHED
    assert ctx.tool_calls_used == 1


async def test_budget_is_enforced() -> None:
    executor, _ = setup(make_tool("search", ok))
    ctx = ExecutionContext(run_id="r", max_tool_calls=1)
    await executor.execute(call("search", q="a"), ctx)
    r = await executor.execute(call("search", q="b"), ctx)
    assert r.is_error and "budget" in r.content
    assert ctx.invocations[-1].status is InvocationStatus.REJECTED


async def test_write_tool_requires_approval_and_is_rejected_without_handler() -> None:
    invoked = False

    async def write(args: dict[str, Any]) -> ToolResult:
        nonlocal invoked
        invoked = True
        return ToolResult(content="written")

    executor, ctx = setup(make_tool("write", write, permission=PermissionLevel.WRITE))
    r = await executor.execute(call("write", q="x"), ctx)
    assert r.is_error and "requires human approval" in r.content
    assert not invoked


async def test_only_the_exact_approved_call_runs() -> None:
    registry = ToolRegistry()
    registry.register(make_tool("write", ok, permission=PermissionLevel.WRITE))
    executor = ToolExecutor(registry, ToolPolicy())
    approved = args_hash("write", {"q": "x"})
    ctx = ExecutionContext(run_id="r", max_tool_calls=5, tainted=True, approved=frozenset({approved}))
    r = await executor.execute(call("write", q="y"), ctx)  # different arguments: not approved
    assert r.is_error and "write tool after reading external content" in r.content
    r = await executor.execute(call("write", q="x"), ctx)
    assert not r.is_error and ctx.invocations[-1].status is InvocationStatus.SUCCEEDED


async def test_tools_not_offered_to_the_caller_are_refused() -> None:
    invoked: list[str] = []

    async def read(args: dict[str, Any]) -> ToolResult:
        invoked.append(args["q"])
        return ToolResult(content="ok")

    executor, _ = setup(make_tool("search", read), make_tool("other", read))
    ctx = ExecutionContext(run_id="r", max_tool_calls=5, allowed_tools=frozenset({"search"}))
    r = await executor.execute(call("other", q="x"), ctx)
    assert r.is_error and "Available tools: search" in r.content
    assert ctx.invocations[-1].status is InvocationStatus.REJECTED and invoked == []


class Journal:
    def __init__(self) -> None:
        self.records: dict[str, ToolInvocationRecord] = {}

    async def record_invocation(self, record: ToolInvocationRecord, task_id: str | None) -> None:
        self.records[record.id] = record

    async def find_invocations(self, run_id: str, h: str) -> list[ToolInvocationRecord]:
        return [r for r in self.records.values() if r.run_id == run_id and r.args_hash == h]


async def test_write_calls_are_journalled_and_never_repeated() -> None:
    calls: list[str] = []

    async def write(args: dict[str, Any]) -> ToolResult:
        calls.append(args["q"])
        return ToolResult(content="written")

    registry = ToolRegistry()
    registry.register(make_tool("write", write, permission=PermissionLevel.WRITE))
    journal = Journal()
    executor = ToolExecutor(registry, ToolPolicy(), journal=journal)

    def ctx() -> ExecutionContext:
        return ExecutionContext(
            run_id="r", max_tool_calls=5, approved=frozenset({args_hash("write", {"q": "x"})})
        )

    first = ctx()
    await executor.execute(call("write", q="x"), first)
    assert calls == ["x"]
    # One journal row, written as `started` before the call and updated in place with the outcome.
    assert [r.status for r in journal.records.values()] == [InvocationStatus.SUCCEEDED]

    again = ctx()  # e.g. the action node re-running after a restart
    r = await executor.execute(call("write", q="x"), again)
    assert calls == ["x"] and "already made" in r.content
    assert again.invocations[-1].status is InvocationStatus.CACHED

    # A crash between "started" and the outcome: the call is reported as outcome unknown, not retried.
    crashed = ToolInvocationRecord(
        run_id="r2",
        tool="write",
        arguments={"q": "x"},
        args_hash=args_hash("write", {"q": "x"}),
        permission=PermissionLevel.WRITE,
        status=InvocationStatus.STARTED,
    )
    journal.records[crashed.id] = crashed
    ctx2 = ExecutionContext(run_id="r2", max_tool_calls=5, approved=frozenset({crashed.args_hash}))
    r = await executor.execute(call("write", q="x"), ctx2)
    assert r.is_error and "outcome was never recorded" in r.content
    assert ctx2.invocations[-1].status is InvocationStatus.OUTCOME_UNKNOWN and calls == ["x"]


async def test_allowlist_and_untrusted_output_taints_run() -> None:
    executor, ctx = setup(
        make_tool("web", ok, trusted=False),
        make_tool("other", ok),
        policy=ToolPolicy(allowlist=frozenset({"web"})),
    )
    r = await executor.execute(call("other", q="x"), ctx)
    assert r.is_error and "allowlist" in r.content
    assert not ctx.tainted
    await executor.execute(call("web", q="x"), ctx)
    assert ctx.tainted


async def test_timeout_and_retry_for_read_tools_only() -> None:
    attempts = {"read": 0, "write": 0}

    async def flaky_read(args: dict[str, Any]) -> ToolResult:
        attempts["read"] += 1
        if attempts["read"] < 3:
            raise ToolInfrastructureError("connection reset")
        return ToolResult(content="finally")

    async def slow(args: dict[str, Any]) -> ToolResult:
        await asyncio.sleep(1)
        return ToolResult(content="late")

    executor, ctx = setup(
        make_tool("read", flaky_read), make_tool("slow", slow, timeout_s=0.01), max_retries=2
    )
    r = await executor.execute(call("read", q="x"), ctx)
    assert r.content == "finally" and ctx.invocations[-1].attempts == 3

    r = await executor.execute(call("slow", q="x"), ctx)
    assert r.is_error and ctx.invocations[-1].status is InvocationStatus.TIMEOUT

    async def failing_write(args: dict[str, Any]) -> ToolResult:
        attempts["write"] += 1
        raise ToolInfrastructureError("reset")

    registry = ToolRegistry()
    registry.register(make_tool("w", failing_write, permission=PermissionLevel.WRITE))
    wexec = ToolExecutor(registry, ToolPolicy(), max_retries=2, retry_backoff_s=0)
    approved = frozenset({args_hash("w", {"q": "x"})})
    await wexec.execute(call("w", q="x"), ExecutionContext(run_id="r", max_tool_calls=5, approved=approved))
    assert attempts["write"] == 1  # side-effecting tools are never auto-retried


async def test_tool_exceptions_and_large_output_are_contained() -> None:
    async def boom(args: dict[str, Any]) -> ToolResult:
        raise RuntimeError("kaput")

    async def huge(args: dict[str, Any]) -> ToolResult:
        return ToolResult(content="x" * 500)

    executor, ctx = setup(make_tool("boom", boom), make_tool("huge", huge), max_result_chars=100)
    r = await executor.execute(call("boom", q="x"), ctx)
    assert r.is_error and "RuntimeError: kaput" in r.content
    r = await executor.execute(call("huge", q="x"), ctx)
    assert r.truncated and len(r.content) < 150


# ---- registry & built-ins -------------------------------------------------------------------------


def test_registry_rejects_invalid_schemas_and_caps_selection() -> None:
    registry = ToolRegistry()
    bad = make_tool("bad", ok).descriptor.model_copy(update={"input_schema": {"type": "string"}})
    with pytest.raises(ToolRegistrationError):
        registry.register(ToolHandle(bad, ok))
    for i in range(10):
        registry.register(make_tool(f"t{i}", ok))
    assert len(registry.select(limit=6)) == 6
    registry.unregister_server("test")
    assert registry.all() == []


def test_qualify_produces_provider_safe_names() -> None:
    assert qualify("my.server", "get file") == "my_server__get_file"
    assert len(qualify("s" * 40, "t" * 40)) == 64


@pytest.mark.parametrize(
    ("expr", "value"), [("(17*23)+4", 395), ("2^10", 1024), ("-3 + 1.5", -1.5), ("7 // 2", 3)]
)
def test_safe_eval(expr: str, value: float) -> None:
    assert safe_eval(expr) == value


@pytest.mark.parametrize("expr", ["__import__('os')", "a + 1", "2 ** 1000", "1/0", "x" * 300, "[1,2]"])
def test_safe_eval_rejects(expr: str) -> None:
    with pytest.raises(ValueError):
        safe_eval(expr)


async def test_builtin_tools_through_executor() -> None:
    registry = ToolRegistry()
    register_builtin_tools(registry)
    executor = ToolExecutor(registry, ToolPolicy())
    ctx = ExecutionContext(run_id="r", max_tool_calls=5)
    r = await executor.execute(call("builtin__calculator", expression="10/4"), ctx)
    assert r.content == "10/4 = 2.5"
    r = await executor.execute(call("builtin__current_time", timezone="Asia/Kolkata"), ctx)
    assert "+05:30" in r.content
    r = await executor.execute(call("builtin__current_time", timezone="Mars/Base"), ctx)
    assert r.is_error
    assert not ctx.tainted  # first-party tools don't taint the run
