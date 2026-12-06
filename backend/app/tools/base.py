"""Source-agnostic tool model.

A tool is a `ToolDescriptor` (what the model and the policy see) plus an invoker (how to run it).
Local in-process tools and MCP-discovered tools (Phase 2) both produce `ToolHandle`s, so the
registry, policy, executor and agent loop never care where a tool comes from.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.llm.types import ToolSpec

_NAME_SAFE = re.compile(r"[^a-zA-Z0-9_-]")


class PermissionLevel(StrEnum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"

    @property
    def rank(self) -> int:
        return {"read": 0, "write": 1, "destructive": 2}[self.value]


def qualify(server: str, name: str) -> str:
    """Provider-safe unique tool name: `server__tool`, restricted to [a-zA-Z0-9_-], max 64 chars."""
    qualified = f"{_NAME_SAFE.sub('_', server)}__{_NAME_SAFE.sub('_', name)}"
    return qualified[:64]


class ToolDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True)

    qualified_name: str
    server: str
    name: str
    description: str
    input_schema: dict[str, Any]
    permission: PermissionLevel
    source: Literal["local", "mcp"]
    capability_tags: frozenset[str] = frozenset()
    # Output from tools that read external content (web pages, documents) is untrusted and taints
    # the run: subsequent non-read tool calls require approval.
    trusted_output: bool = False
    timeout_s: float | None = None
    enabled: bool = True
    available: bool = True

    def to_spec(self) -> ToolSpec:
        return ToolSpec(name=self.qualified_name, description=self.description, parameters=self.input_schema)


class ToolResult(BaseModel):
    content: str
    is_error: bool = False
    structured: dict[str, Any] | None = None
    truncated: bool = False


class ToolInvoker(Protocol):
    async def __call__(self, arguments: dict[str, Any]) -> ToolResult: ...


class ToolInfrastructureError(Exception):
    """Transport/connectivity failure (not a tool-level error). Retryable for read tools."""


@dataclass(frozen=True)
class ToolHandle:
    descriptor: ToolDescriptor
    invoke: ToolInvoker


class LocalToolDefinition(BaseModel):
    """Convenience for declaring in-process tools."""

    name: str
    description: str
    input_schema: dict[str, Any]
    permission: PermissionLevel = PermissionLevel.READ
    capability_tags: frozenset[str] = Field(default_factory=frozenset)
    timeout_s: float | None = None
