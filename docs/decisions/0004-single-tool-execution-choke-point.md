# ADR-0004: All tool calls go through one ToolExecutor; default-deny policy

**Status:** Proposed · 2026-12-05

## Context
Tools come from MCP servers we may not control. Retrieved content may contain prompt injection. Approval,
audit and budgets must not be bypassable.

## Decision
A single `ToolExecutor` does validation, policy, approval interrupts, dedupe/cache, timeouts, retries and
audit. Tools are disabled unless allowlisted. MCP annotations can only raise restrictions. After the run has
read external content, any non-read call requires approval.

## Consequences
- More approval prompts in write-heavy workflows. Per-role auto-approval can relax this later, explicitly.
- Adding an MCP server needs no code, only config, and is safe by default.
