"""First-party workspace tool: save a text file under one directory (architecture §11, filesystem abuse).

It is a `write` tool, so it runs only after a human approved the exact call. Even then it is confined:
- the path must be relative and stay inside the workspace root after resolving `..` and links;
- only plain-text formats (.md, .txt, .csv, .json, .html) and at most 1 MB;
- an existing file is replaced only when the call says `overwrite: true` (visible to the reviewer);
- Windows device names (CON, NUL, …) are refused.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path, PurePosixPath
from typing import Any

from app.tools.base import PermissionLevel, ToolDescriptor, ToolHandle, ToolResult, qualify
from app.tools.registry import ToolRegistry

SERVER = "workspace"
ALLOWED_SUFFIXES = frozenset({".md", ".txt", ".csv", ".json", ".html"})
MAX_BYTES = 1_000_000
MAX_PATH_CHARS = 200
_RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$", re.IGNORECASE)
_SAFE_PART = re.compile(r"^[\w .\-]+$")

SAVE_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Relative path inside the workspace, e.g. 'reports/vector-dbs.md'",
            "maxLength": MAX_PATH_CHARS,
        },
        "content": {"type": "string", "description": "Full text content of the file"},
        "overwrite": {"type": "boolean", "description": "Replace the file if it exists (default false)"},
    },
    "required": ["path", "content"],
    "additionalProperties": False,
}


class WorkspacePathError(ValueError):
    pass


def resolve_in_workspace(root: Path, relative: str) -> Path:
    """The absolute target for `relative`, or WorkspacePathError if it would leave the workspace."""
    text = relative.strip().replace("\\", "/")
    if not text or len(text) > MAX_PATH_CHARS:
        raise WorkspacePathError("path is empty or too long")
    pure = PurePosixPath(text)
    if pure.is_absolute() or re.match(r"^[A-Za-z]:", text):
        raise WorkspacePathError("path must be relative to the workspace")
    parts = pure.parts
    if any(p in {"..", "."} for p in parts):
        raise WorkspacePathError("path may not contain '.' or '..' segments")
    for part in parts:
        if not _SAFE_PART.match(part) or _RESERVED.match(part) or part.endswith((" ", ".")):
            raise WorkspacePathError(f"unsupported path segment '{part}'")
    if pure.suffix.lower() not in ALLOWED_SUFFIXES:
        raise WorkspacePathError(f"file type not allowed; use one of {', '.join(sorted(ALLOWED_SUFFIXES))}")
    base = root.resolve()
    target = (base / Path(*parts)).resolve()
    if not target.is_relative_to(base) or target == base:
        raise WorkspacePathError("path resolves outside the workspace")
    return target


def make_save_file(root: Path) -> Any:
    async def save_file(arguments: dict[str, Any]) -> ToolResult:
        content = str(arguments["content"])
        data = content.encode("utf-8")
        if len(data) > MAX_BYTES:
            return ToolResult(content=f"Error: content exceeds {MAX_BYTES} bytes", is_error=True)
        try:
            target = resolve_in_workspace(root, str(arguments["path"]))
        except WorkspacePathError as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True)
        overwrite = bool(arguments.get("overwrite", False))

        def write() -> tuple[str | None, str]:
            base = root.resolve()
            if target.exists() and not overwrite:
                return "file exists (set overwrite to true to replace it)", ""
            if target.exists() and not target.is_file():
                return "target is not a regular file", ""
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-check after creating parents: a link created meanwhile must not redirect the write.
            if not target.parent.resolve().is_relative_to(base):
                return "path resolves outside the workspace", ""
            target.write_bytes(data)
            return None, target.relative_to(base).as_posix()

        error, relative = await asyncio.to_thread(write)
        if error:
            return ToolResult(content=f"Error: {error}", is_error=True)
        return ToolResult(
            content=f"Saved {len(data)} bytes to workspace/{relative}",
            structured={"path": relative, "bytes": len(data)},
        )

    return save_file


def register_workspace_tools(registry: ToolRegistry, root: Path) -> None:
    registry.register(
        ToolHandle(
            descriptor=ToolDescriptor(
                qualified_name=qualify(SERVER, "save_file"),
                server=SERVER,
                name="save_file",
                description=(
                    "Save a text file (.md, .txt, .csv, .json, .html) in the agent's workspace folder. "
                    "Requires human approval."
                ),
                input_schema=SAVE_FILE_SCHEMA,
                permission=PermissionLevel.WRITE,
                source="local",
                capability_tags=frozenset({"filesystem", "action"}),
                trusted_output=True,
                timeout_s=10,
            ),
            invoke=make_save_file(root),
        )
    )
