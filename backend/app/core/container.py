"""Application container: builds and owns long-lived services for the process lifetime.

Storage backends are chosen by settings: `DATABASE_URL` enables the Postgres run store and checkpointer,
`REDIS_URL` the Redis event log and tool-result cache. Unset, everything is in memory. Objects are
built here without connecting; `start()` connects, migrates and then resumes interrupted runs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.core.config import BACKEND_ROOT, Settings
from app.core.logging import get_logger
from app.core.tracing import configure_tracing
from app.execution.dispatch import Doorbell, MemoryDoorbell, RedisDoorbell
from app.execution.events import EventLog, MemoryEventLog, RedisEventLog
from app.execution.run_executor import RunExecutor
from app.llm.factory import build_gateway
from app.llm.gateway import LLMGateway
from app.mcp.config import MCPConfig, load_mcp_config
from app.mcp.manager import ClientFactory, MCPClientManager, default_client_factory
from app.orchestration.deps import GraphDeps
from app.orchestration.graph import checkpoint_serde
from app.persistence.store import MemoryRunStore, RunStore
from app.research.config import load_research_config
from app.tools.cache import RedisToolCache, ToolResultCache
from app.tools.executor import ToolExecutor
from app.tools.local.builtin import register_builtin_tools
from app.tools.local.workspace import register_workspace_tools
from app.tools.policy import ToolPolicy
from app.tools.registry import ToolRegistry

log = get_logger(__name__)


@dataclass
class Container:
    settings: Settings
    gateway: LLMGateway
    registry: ToolRegistry
    executor: ToolExecutor
    mcp: MCPClientManager
    runs: RunExecutor
    on_start: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    on_close: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    # Readiness probes of storage backends (name -> raises if unreachable), used by GET /ready.
    checks: dict[str, Callable[[], Awaitable[None]]] = field(default_factory=dict)

    async def start(self) -> None:
        for step in self.on_start:
            await step()
        await self.mcp.start(wait_s=self.settings.mcp_startup_wait_s)
        if self.settings.auto_resume_runs:
            await self.runs.recover()

    async def aclose(self) -> None:
        await self.runs.shutdown()
        await self.mcp.stop()
        for step in reversed(self.on_close):
            try:
                await step()
            except Exception:
                log.exception("container.close_failed")
        await self.gateway.aclose()


def build_container(
    settings: Settings,
    *,
    gateway: LLMGateway | None = None,
    mcp_config: MCPConfig | None = None,
    mcp_client_factory: ClientFactory = default_client_factory,
) -> Container:
    if settings.run_role != "inline" and (settings.database_url is None or settings.redis_url is None):
        raise RuntimeError(f"RUN_ROLE={settings.run_role} needs DATABASE_URL and REDIS_URL")
    configure_tracing(settings)
    registry = ToolRegistry()
    register_builtin_tools(registry)
    register_workspace_tools(registry, settings.workspace_dir)
    executor = ToolExecutor(registry, ToolPolicy(), default_timeout_s=settings.tool_timeout_s)
    if mcp_config is None:
        mcp_config = (
            load_mcp_config(
                settings.mcp_config_path, env_files=(BACKEND_ROOT.parent / ".env", BACKEND_ROOT / ".env")
            )
            if settings.mcp_enabled
            else MCPConfig()
        )
    gateway = gateway or build_gateway(settings)
    on_start: list[Callable[[], Awaitable[None]]] = []
    on_close: list[Callable[[], Awaitable[None]]] = []
    checks: dict[str, Callable[[], Awaitable[None]]] = {}

    store: RunStore = MemoryRunStore()
    checkpointer: Any = None
    if settings.database_url is not None:
        from app.persistence.checkpoint import ThreadedPostgresSaver, make_pool
        from app.persistence.db import make_engine, migrate
        from app.persistence.store import PostgresRunStore

        url = settings.database_url.get_secret_value()
        pg_store = PostgresRunStore(make_engine(url))
        saver = ThreadedPostgresSaver(make_pool(url), serde=checkpoint_serde())
        store, checkpointer = pg_store, saver

        async def start_db() -> None:
            if settings.db_auto_migrate:
                await migrate(url)
            await pg_store.start()
            await saver.asetup()
            log.info("storage.postgres_ready")

        on_start.append(start_db)
        on_close.extend([saver.aclose, pg_store.aclose])
        checks["postgres"] = pg_store.start  # runs SELECT 1

    events: EventLog = MemoryEventLog()
    doorbell: Doorbell = MemoryDoorbell()
    deps = GraphDeps(
        gateway=gateway,
        registry=registry,
        executor=executor,
        research=load_research_config(settings.research_config_path),
        max_actions=settings.max_actions_per_run,
    )
    if settings.redis_url is not None:
        import redis.asyncio as redis

        client = redis.from_url(settings.redis_url.get_secret_value())
        redis_events = RedisEventLog(client)
        events = redis_events
        doorbell = RedisDoorbell(client)
        ttl = settings.tool_cache_ttl_s

        def redis_cache(run_id: str) -> ToolResultCache:
            return RedisToolCache(client, run_id, ttl)

        deps.cache_factory = redis_cache

        async def start_redis() -> None:
            await client.ping()
            log.info("storage.redis_ready")

        async def close_redis() -> None:
            await redis_events.aclose()
            await client.aclose()

        async def ping_redis() -> None:
            await client.ping()

        on_start.append(start_redis)
        on_close.append(close_redis)
        checks["redis"] = ping_redis

    runs = RunExecutor(
        deps,
        checkpointer=checkpointer,
        store=store,
        events=events,
        max_concurrent_runs=settings.max_concurrent_runs,
        role=settings.run_role,
        doorbell=doorbell,
    )
    return Container(
        settings=settings,
        gateway=gateway,
        registry=registry,
        executor=executor,
        mcp=MCPClientManager(mcp_config, registry, client_factory=mcp_client_factory),
        runs=runs,
        on_start=on_start,
        on_close=on_close,
        checks=checks,
    )
