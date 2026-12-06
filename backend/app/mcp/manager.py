"""MCP client manager: connection lifecycle, discovery, refresh and invocation for all servers.

One `ServerConnection` per configured server runs a supervisor task that owns the MCP client. The SDK
uses anyio cancel scopes that must be entered and exited in the same task, so the client context is
opened and closed only inside that supervisor; other tasks just issue requests on the live session.

Tool-list changes are picked up three ways:
- `subscriptions/listen` (protocol 2026-07-28 and later),
- legacy `notifications/tools/list_changed` (older protocol versions),
- explicit refresh (API endpoint) and on every reconnect.

When a server is unreachable its tools stay registered but are marked unavailable, so the model is
not offered them and the API can show why.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from mcp import Client, StdioServerParameters, types
from mcp.client import streamable_http as mcp_http
from mcp.client.session import MessageHandlerFnT
from mcp.client.stdio import get_default_environment
from mcp.client.subscriptions import ListenNotSupportedError
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel

from app.core.logging import get_logger
from app.mcp.adapter import to_descriptor, to_tool_result
from app.mcp.config import MCPConfig, MCPServerConfig
from app.tools.base import ToolDescriptor, ToolHandle, ToolInfrastructureError, ToolInvoker, ToolResult
from app.tools.registry import ToolRegistry

log = get_logger(__name__)

MessageHandler = MessageHandlerFnT
ClientFactory = Callable[[MCPServerConfig, MessageHandler], AbstractAsyncContextManager[Client]]


class ServerState(StrEnum):
    DISABLED = "disabled"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"
    STOPPED = "stopped"


class ServerStatus(BaseModel):
    name: str
    transport: str
    state: ServerState
    tool_count: int = 0
    enabled_tool_count: int = 0
    protocol_version: str | None = None
    last_refreshed_at: datetime | None = None
    last_error: str | None = None


@asynccontextmanager
async def default_client_factory(
    config: MCPServerConfig, message_handler: MessageHandler
) -> AsyncIterator[Client]:
    if config.transport == "stdio":
        assert config.command is not None
        params = StdioServerParameters(
            command=config.command,
            args=config.args,
            # Only a safe base environment plus explicitly configured variables reach the child.
            env={**get_default_environment(), **config.env},
            cwd=config.cwd,
        )
        async with Client(
            params, read_timeout_seconds=config.timeout_s, message_handler=message_handler
        ) as client:
            yield client
    else:
        assert config.url is not None
        async with mcp_http.create_mcp_http_client(headers=config.headers or None) as http_client:  # type: ignore[attr-defined]  # SDK re-export
            transport = mcp_http.streamable_http_client(config.url, http_client=http_client)
            async with Client(
                transport, read_timeout_seconds=config.timeout_s, message_handler=message_handler
            ) as client:
                yield client


def _fingerprint(descriptor: ToolDescriptor) -> str:
    payload = json.dumps([descriptor.description, descriptor.input_schema], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


class ServerConnection:
    def __init__(
        self,
        config: MCPServerConfig,
        registry: ToolRegistry,
        client_factory: ClientFactory,
        *,
        max_backoff_s: float = 60.0,
    ) -> None:
        self.config = config
        self.registry = registry
        self.client_factory = client_factory
        self.max_backoff_s = max_backoff_s
        self.status = ServerStatus(name=config.name, transport=config.transport, state=ServerState.CONNECTING)
        self._client: Client | None = None
        self._stop = asyncio.Event()
        self._reconnect = asyncio.Event()
        self._first_attempt_done = asyncio.Event()
        self._refresh_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._background: set[asyncio.Task[Any]] = set()
        self._fingerprints: dict[str, str] = {}

    # ---- lifecycle ----------------------------------------------------------------------------

    def start(self) -> None:
        self._task = asyncio.create_task(self._supervise(), name=f"mcp:{self.config.name}")

    async def wait_first_attempt(self) -> None:
        await self._first_attempt_done.wait()

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except TimeoutError:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
        self.status.state = ServerState.STOPPED

    async def _supervise(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            self.status.state = ServerState.CONNECTING
            try:
                async with self.client_factory(self.config, self._on_message) as client:
                    self._client = client
                    self.status.protocol_version = client.protocol_version
                    await self.refresh()
                    self.status.state = ServerState.CONNECTED
                    self.status.last_error = None
                    backoff = 1.0
                    self._first_attempt_done.set()
                    log.info(
                        "mcp.connected",
                        server=self.config.name,
                        tools=self.status.tool_count,
                        protocol=client.protocol_version,
                    )
                    watcher = asyncio.create_task(self._watch_changes(client))
                    try:
                        await self._wait_for_stop_or_reconnect()
                    finally:
                        watcher.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await watcher
            except Exception as exc:
                self.status.state = ServerState.FAILED
                self.status.last_error = _describe(exc)
                log.warning(
                    "mcp.connection_failed",
                    server=self.config.name,
                    error=self.status.last_error,
                    retry_in_s=backoff,
                )
            finally:
                self._client = None
                self.registry.set_server_available(self.config.name, False)
                self._first_attempt_done.set()

            if self._stop.is_set():
                break
            self._reconnect.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            backoff = min(backoff * 2, self.max_backoff_s)

    async def _wait_for_stop_or_reconnect(self) -> None:
        stop = asyncio.create_task(self._stop.wait())
        reconnect = asyncio.create_task(self._reconnect.wait())
        try:
            await asyncio.wait({stop, reconnect}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (stop, reconnect):
                task.cancel()
        if self._reconnect.is_set() and not self._stop.is_set():
            raise ConnectionError("connection reported broken; reconnecting")

    # ---- change notifications -----------------------------------------------------------------

    async def _watch_changes(self, client: Client) -> None:
        try:
            async with client.listen(tools_list_changed=True) as subscription:
                if not subscription.honored.tools_list_changed:
                    return
                async for _event in subscription:
                    await self._safe_refresh("listen")
        except ListenNotSupportedError:
            return  # older protocol: the legacy notification handler covers it
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("mcp.listen_ended", server=self.config.name, error=_describe(exc))

    async def _on_message(self, message: Any) -> None:
        root = getattr(message, "root", message)
        if isinstance(root, types.ToolListChangedNotification):
            task = asyncio.create_task(self._safe_refresh("notification"))
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def _safe_refresh(self, reason: str) -> None:
        try:
            await self.refresh()
            log.info(
                "mcp.tools_refreshed", server=self.config.name, reason=reason, tools=self.status.tool_count
            )
        except Exception as exc:
            log.warning("mcp.refresh_failed", server=self.config.name, error=_describe(exc))

    # ---- discovery ----------------------------------------------------------------------------

    async def refresh(self) -> None:
        client = self._client
        if client is None:
            raise ToolInfrastructureError(f"MCP server '{self.config.name}' is not connected")
        async with self._refresh_lock:
            tools: list[types.Tool] = []
            cursor: str | None = None
            for _ in range(100):  # pagination guard
                page = await client.list_tools(cursor=cursor, cache_mode="refresh")
                tools.extend(page.tools)
                cursor = page.next_cursor
                if not cursor:
                    break

            handles = [
                ToolHandle(descriptor=to_descriptor(self.config, t), invoke=self._invoker(t.name))
                for t in tools
            ]
            self._log_changes([h.descriptor for h in handles])
            accepted = self.registry.replace_server(self.config.name, handles)
            self.status.tool_count = accepted
            self.status.enabled_tool_count = sum(
                1
                for h in self.registry.all()
                if h.descriptor.server == self.config.name and h.descriptor.enabled
            )
            self.status.last_refreshed_at = datetime.now(UTC)

    def _log_changes(self, descriptors: list[ToolDescriptor]) -> None:
        current = {d.name: _fingerprint(d) for d in descriptors}
        if self._fingerprints:
            for name in current.keys() - self._fingerprints.keys():
                enabled = self.config.tools.is_allowed(name)
                log.warning("mcp.tool_added", server=self.config.name, tool=name, enabled=enabled)
            for name in self._fingerprints.keys() - current.keys():
                log.info("mcp.tool_removed", server=self.config.name, tool=name)
            for name in current.keys() & self._fingerprints.keys():
                if current[name] != self._fingerprints[name]:
                    log.warning("mcp.tool_definition_changed", server=self.config.name, tool=name)
        self._fingerprints = current

    # ---- invocation ---------------------------------------------------------------------------

    def _invoker(self, tool_name: str) -> ToolInvoker:
        async def invoke(arguments: dict[str, Any]) -> ToolResult:
            return await self.call_tool(tool_name, arguments)

        return invoke

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        client = self._client
        if client is None:
            raise ToolInfrastructureError(f"MCP server '{self.config.name}' is not connected")
        try:
            result = await client.call_tool(tool_name, arguments, read_timeout_seconds=self.config.timeout_s)
        except MCPError as exc:
            if exc.error.code == types.CONNECTION_CLOSED:
                self._reconnect.set()
                raise ToolInfrastructureError(f"connection to '{self.config.name}' closed") from exc
            if exc.error.code == types.REQUEST_TIMEOUT:
                raise TimeoutError(str(exc)) from exc
            # Protocol-level rejection (e.g. invalid params): report to the model, don't retry.
            return ToolResult(content=f"MCP error {exc.error.code}: {exc.error.message}", is_error=True)
        except (TimeoutError, asyncio.CancelledError):
            raise
        except Exception as exc:  # transport failure: broken stream, HTTP error, dead process
            self._reconnect.set()
            raise ToolInfrastructureError(f"'{self.config.name}' transport error: {_describe(exc)}") from exc
        return to_tool_result(result)


class MCPClientManager:
    def __init__(
        self,
        config: MCPConfig,
        registry: ToolRegistry,
        *,
        client_factory: ClientFactory = default_client_factory,
    ) -> None:
        self.config = config
        self.registry = registry
        self.client_factory = client_factory
        self.connections: dict[str, ServerConnection] = {}

    async def start(self, *, wait_s: float = 10.0) -> None:
        """Start all enabled servers; wait up to `wait_s` for first connection attempts. Servers
        that are still down keep retrying in the background; the app starts regardless."""
        for name, server in self.config.servers.items():
            if not server.enabled:
                log.info(
                    "mcp.server_disabled", server=name, reason=server.disabled_reason or "enabled: false"
                )
                continue
            connection = ServerConnection(server, self.registry, self.client_factory)
            self.connections[name] = connection
            connection.start()
        if self.connections:
            waiters = [asyncio.create_task(c.wait_first_attempt()) for c in self.connections.values()]
            _done, pending = await asyncio.wait(waiters, timeout=wait_s)
            for task in pending:
                task.cancel()

    async def stop(self) -> None:
        await asyncio.gather(*(c.stop() for c in self.connections.values()), return_exceptions=True)

    async def refresh_all(self) -> dict[str, str | None]:
        """Re-discover tools on every connected server. Returns server -> error (None on success)."""
        outcome: dict[str, str | None] = {}
        for name, connection in self.connections.items():
            try:
                await connection.refresh()
                outcome[name] = None
            except Exception as exc:
                outcome[name] = _describe(exc)
        return outcome

    def statuses(self) -> list[ServerStatus]:
        result = []
        for name, server in self.config.servers.items():
            if name in self.connections:
                result.append(self.connections[name].status.model_copy())
            else:
                result.append(
                    ServerStatus(
                        name=name,
                        transport=server.transport,
                        state=ServerState.DISABLED,
                        last_error=server.disabled_reason,
                    )
                )
        return result


def _describe(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        return _describe(exc.exceptions[0])
    message = str(exc)
    return f"{type(exc).__name__}: {message}"[:300] if message else type(exc).__name__
