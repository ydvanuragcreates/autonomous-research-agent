"""First-party in-process tools.

They exist so the agent loop can be built and tested end to end before MCP lands (Phase 2), and they
remain useful afterwards: deterministic arithmetic and the current time are things models get wrong.
"""

from __future__ import annotations

import ast
import operator
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.tools.base import (
    LocalToolDefinition,
    PermissionLevel,
    ToolDescriptor,
    ToolHandle,
    ToolInvoker,
    ToolResult,
    qualify,
)
from app.tools.registry import ToolRegistry

SERVER = "builtin"

_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Any] = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_MAX_EXPR_LEN = 200
_MAX_EXPONENT = 100
_MAX_MAGNITUDE = 1e100


class CalculatorError(ValueError):
    pass


def safe_eval(expression: str) -> float | int:
    """Evaluate an arithmetic expression without `eval`: numbers and + - * / // % ** only."""
    if len(expression) > _MAX_EXPR_LEN:
        raise CalculatorError(f"Expression longer than {_MAX_EXPR_LEN} characters")
    try:
        tree = ast.parse(expression.replace("^", "**"), mode="eval")
    except SyntaxError as exc:
        raise CalculatorError(f"Not a valid arithmetic expression: {exc.msg}") from exc

    def ev(node: ast.AST) -> float | int:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, int | float)
            and not isinstance(node.value, bool)
        ):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > _MAX_EXPONENT:
                raise CalculatorError(f"Exponent larger than {_MAX_EXPONENT}")
            try:
                value = _BIN_OPS[type(node.op)](left, right)
            except ZeroDivisionError as exc:
                raise CalculatorError("Division by zero") from exc
            if isinstance(value, complex) or abs(value) > _MAX_MAGNITUDE:
                raise CalculatorError("Result out of supported range")
            return value  # type: ignore[no-any-return]
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](ev(node.operand))  # type: ignore[no-any-return]
        raise CalculatorError(f"Unsupported element: {type(node).__name__}")

    return ev(tree)


async def _calculator(arguments: dict[str, Any]) -> ToolResult:
    expression = str(arguments["expression"])
    try:
        value = safe_eval(expression)
    except CalculatorError as exc:
        return ToolResult(content=f"Error: {exc}", is_error=True)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return ToolResult(content=f"{expression} = {value}", structured={"result": value})


async def _current_time(arguments: dict[str, Any]) -> ToolResult:
    tz_name = str(arguments.get("timezone") or "UTC")
    try:
        tz = UTC if tz_name.upper() == "UTC" else ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return ToolResult(content=f"Error: unknown IANA timezone '{tz_name}'", is_error=True)
    now = datetime.now(tz)
    return ToolResult(
        content=f"Current time in {tz_name}: {now.isoformat(timespec='seconds')} ({now:%A})",
        structured={"iso": now.isoformat(), "timezone": tz_name},
    )


BUILTIN_TOOLS: list[tuple[LocalToolDefinition, ToolInvoker]] = [
    (
        LocalToolDefinition(
            name="calculator",
            description=(
                "Evaluate an arithmetic expression exactly. Supports numbers, parentheses and "
                "+ - * / // % ** operators. Use it for any calculation instead of computing mentally."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "Arithmetic expression, e.g. '(17 * 23) + 4'",
                        "maxLength": _MAX_EXPR_LEN,
                    }
                },
                "required": ["expression"],
                "additionalProperties": False,
            },
            capability_tags=frozenset({"math"}),
            timeout_s=5,
        ),
        _calculator,
    ),
    (
        LocalToolDefinition(
            name="current_time",
            description="Get the current date and time in an IANA timezone (default UTC).",
            input_schema={
                "type": "object",
                "properties": {
                    "timezone": {
                        "type": "string",
                        "description": "IANA timezone name, e.g. 'UTC', 'Asia/Kolkata', 'America/New_York'",
                    }
                },
                "additionalProperties": False,
            },
            capability_tags=frozenset({"time"}),
            timeout_s=5,
        ),
        _current_time,
    ),
]


def register_builtin_tools(registry: ToolRegistry) -> None:
    for definition, invoker in BUILTIN_TOOLS:
        registry.register(
            ToolHandle(
                descriptor=ToolDescriptor(
                    qualified_name=qualify(SERVER, definition.name),
                    server=SERVER,
                    name=definition.name,
                    description=definition.description,
                    input_schema=definition.input_schema,
                    permission=definition.permission,
                    source="local",
                    capability_tags=definition.capability_tags,
                    trusted_output=True,
                    timeout_s=definition.timeout_s,
                ),
                invoke=invoker,
            )
        )


__all__ = ["PermissionLevel", "register_builtin_tools", "safe_eval"]
