"""Read-tool result cache, scoped to one run.

Identical read calls within a run return the cached result instead of calling the tool again. The Redis
implementation makes this survive a process restart: a task that was in flight when the process died is
re-run from its checkpoint, and its read calls are answered from the cache instead of hitting the web
again (architecture §6.4).
"""

from __future__ import annotations

from typing import Any, Protocol

from app.core.logging import get_logger
from app.tools.base import ToolResult

log = get_logger(__name__)


class ToolResultCache(Protocol):
    async def get(self, key: str) -> ToolResult | None: ...
    async def put(self, key: str, result: ToolResult) -> None: ...


class MemoryToolCache:
    def __init__(self) -> None:
        self._items: dict[str, ToolResult] = {}

    async def get(self, key: str) -> ToolResult | None:
        return self._items.get(key)

    async def put(self, key: str, result: ToolResult) -> None:
        self._items[key] = result

    def __len__(self) -> int:
        return len(self._items)


class RedisToolCache:
    """`toolcache:{run_id}:{args_hash}` with a TTL. Cache failures degrade to a miss, never an error."""

    def __init__(self, client: Any, run_id: str, ttl_s: int) -> None:
        self.client = client
        self.prefix = f"toolcache:{run_id}:"
        self.ttl_s = ttl_s

    async def get(self, key: str) -> ToolResult | None:
        try:
            raw = await self.client.get(self.prefix + key)
        except Exception as exc:
            log.warning("toolcache.get_failed", error=type(exc).__name__)
            return None
        return ToolResult.model_validate_json(raw) if raw else None

    async def put(self, key: str, result: ToolResult) -> None:
        try:
            await self.client.set(self.prefix + key, result.model_dump_json(), ex=self.ttl_s)
        except Exception as exc:
            log.warning("toolcache.put_failed", error=type(exc).__name__)
