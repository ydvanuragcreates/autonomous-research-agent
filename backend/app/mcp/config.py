"""MCP server configuration (`config/mcp_servers.yaml`).

Servers and their tool allowlists are declared here, never in code. Values may reference environment
variables as `${NAME}` or `${NAME:-default}`; they are resolved at load time from the process
environment and the `.env` files, so secrets live only in the environment.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, Field, model_validator

from app.tools.base import PermissionLevel

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class MissingEnvironmentError(ValueError):
    pass


class ToolOverride(BaseModel):
    permission: PermissionLevel | None = None
    timeout_s: float | None = None
    tags: list[str] = Field(default_factory=list)


class ServerToolsConfig(BaseModel):
    # Default-deny: only listed tool names are enabled. ["*"] enables every tool the server
    # exposes, which is only appropriate for first-party servers.
    allow: list[str] = Field(default_factory=list)
    overrides: dict[str, ToolOverride] = Field(default_factory=dict)

    def is_allowed(self, tool: str) -> bool:
        return "*" in self.allow or tool in self.allow


class MCPServerConfig(BaseModel):
    name: str
    transport: Literal["stdio", "streamable_http"]
    enabled: bool = True
    # stdio
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    # streamable_http
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    # behaviour
    trusted_output: bool = False  # True only for servers that never return third-party content
    timeout_s: float = 30.0
    tools: ServerToolsConfig = Field(default_factory=ServerToolsConfig)
    disabled_reason: str | None = None  # set by the loader, e.g. missing environment variable

    @model_validator(mode="after")
    def _check_transport(self) -> MCPServerConfig:
        if self.transport == "stdio" and not self.command:
            raise ValueError(f"MCP server '{self.name}': stdio transport needs 'command'")
        if self.transport == "streamable_http" and not self.url:
            raise ValueError(f"MCP server '{self.name}': streamable_http transport needs 'url'")
        return self


class MCPConfig(BaseModel):
    servers: dict[str, MCPServerConfig] = Field(default_factory=dict)


def interpolate(value: Any, env: Mapping[str, str | None]) -> Any:
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            resolved = env.get(name)
            if resolved:
                return resolved
            if default is not None:
                return default
            raise MissingEnvironmentError(name)

        return _VAR.sub(replace, value)
    if isinstance(value, list):
        return [interpolate(v, env) for v in value]
    if isinstance(value, dict):
        return {k: interpolate(v, env) for k, v in value.items()}
    return value


def load_mcp_config(path: Path, *, env_files: tuple[Path, ...] = ()) -> MCPConfig:
    if not path.exists():
        return MCPConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    env: dict[str, str | None] = {}
    for env_file in env_files:
        if env_file.exists():
            env.update(dotenv_values(env_file))
    env.update(os.environ)

    servers: dict[str, MCPServerConfig] = {}
    for name, server_raw in (raw.get("servers") or {}).items():
        try:
            resolved = interpolate(server_raw, env)
            servers[name] = MCPServerConfig.model_validate({"name": name, **resolved})
        except MissingEnvironmentError as exc:
            # A server whose secret is missing is disabled, not fatal: the rest of the system runs.
            # The uninterpolated config holds only `${...}` placeholders, never secret values.
            servers[name] = MCPServerConfig.model_validate(
                {
                    "name": name,
                    **server_raw,
                    "enabled": False,
                    "disabled_reason": f"environment variable {exc} not set",
                }
            )
    return MCPConfig(servers=servers)
