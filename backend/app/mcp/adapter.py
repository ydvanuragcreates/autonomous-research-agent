"""Translation between MCP protocol objects and the agent's source-agnostic tool model.

Permission rule: a tool's effective permission starts from the configured override (an explicit
human decision) or `write` when nothing is configured. Annotations come from the server, which may be
wrong or malicious, so they can only *raise* the permission level, never lower it.
"""

from __future__ import annotations

import json
import re

from mcp import types

from app.mcp.config import MCPServerConfig
from app.tools.base import PermissionLevel, ToolDescriptor, ToolResult, qualify

MAX_DESCRIPTION_CHARS = 1000
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def resolve_permission(
    configured: PermissionLevel | None, annotations: types.ToolAnnotations | None
) -> PermissionLevel:
    effective = configured or PermissionLevel.WRITE
    floor = PermissionLevel.READ
    if annotations is not None and annotations.read_only_hint is not True:
        if annotations.read_only_hint is False:
            # Per the MCP spec, destructive_hint defaults to true for non-read-only tools.
            floor = (
                PermissionLevel.WRITE
                if annotations.destructive_hint is False
                else PermissionLevel.DESTRUCTIVE
            )
        elif annotations.destructive_hint is True:
            floor = PermissionLevel.DESTRUCTIVE
    return effective if effective.rank >= floor.rank else floor


def sanitise_description(text: str | None) -> str:
    cleaned = _CONTROL_CHARS.sub("", text or "").strip()
    if len(cleaned) > MAX_DESCRIPTION_CHARS:
        cleaned = cleaned[:MAX_DESCRIPTION_CHARS] + "…"
    return cleaned


def to_descriptor(server: MCPServerConfig, tool: types.Tool) -> ToolDescriptor:
    override = server.tools.overrides.get(tool.name)
    schema = dict(tool.input_schema or {})
    if not schema:
        schema = {"type": "object", "properties": {}}
    schema.pop("title", None)  # noise for the model
    return ToolDescriptor(
        qualified_name=qualify(server.name, tool.name),
        server=server.name,
        name=tool.name,
        description=sanitise_description(tool.description or tool.title),
        input_schema=schema,
        permission=resolve_permission(override.permission if override else None, tool.annotations),
        source="mcp",
        capability_tags=frozenset(override.tags if override else ()),
        trusted_output=server.trusted_output,
        timeout_s=(override.timeout_s if override and override.timeout_s else server.timeout_s),
        enabled=server.tools.is_allowed(tool.name),
    )


def to_tool_result(result: types.CallToolResult) -> ToolResult:
    parts: list[str] = []
    for block in result.content:
        if isinstance(block, types.TextContent):
            parts.append(block.text)
        elif isinstance(block, types.ImageContent | types.AudioContent):
            parts.append(f"[{block.type} content ({block.mime_type}) omitted]")
        elif isinstance(block, types.ResourceLink):
            parts.append(f"[resource link: {block.uri}]")
        elif isinstance(block, types.EmbeddedResource):
            resource = block.resource
            if isinstance(resource, types.TextResourceContents):
                parts.append(resource.text)
            else:
                parts.append(f"[binary resource omitted: {resource.uri}]")
    structured = result.structured_content if isinstance(result.structured_content, dict) else None
    if not parts and structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False))
    return ToolResult(content="\n".join(parts), is_error=bool(result.is_error), structured=structured)
