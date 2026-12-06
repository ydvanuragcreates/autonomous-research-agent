"""Tool permission policy.

Decides, from configuration and the tool descriptor only, whether a call may run and whether it
needs human approval. Model output never influences this decision.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.tools.base import PermissionLevel, ToolDescriptor


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    requires_approval: bool
    reason: str = ""


@dataclass
class ToolPolicy:
    # None = every registered tool is allowed (only acceptable while all tools are local and
    # first-party). MCP servers bring their own per-server allowlists in Phase 2.
    allowlist: frozenset[str] | None = None

    def evaluate(self, descriptor: ToolDescriptor, *, tainted: bool) -> PolicyDecision:
        if not descriptor.enabled:
            return PolicyDecision(False, False, "tool is disabled")
        if not descriptor.available:
            return PolicyDecision(False, False, "tool is currently unavailable")
        if self.allowlist is not None and descriptor.qualified_name not in self.allowlist:
            return PolicyDecision(False, False, "tool is not on the allowlist")
        if descriptor.permission is PermissionLevel.DESTRUCTIVE:
            return PolicyDecision(True, True, "destructive tool")
        if descriptor.permission is PermissionLevel.WRITE:
            reason = "write tool after reading external content" if tainted else "write tool"
            return PolicyDecision(True, True, reason)
        return PolicyDecision(True, False)
