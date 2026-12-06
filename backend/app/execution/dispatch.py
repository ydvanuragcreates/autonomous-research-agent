"""Wake-ups from the api to the worker (ADR-0013).

The run table is the queue: the api writes what the worker must do into the run row (phase `queued`,
the resume value, `cancel_requested`), then rings the doorbell so the worker looks now instead of at
its next poll. A lost ring only delays work until that poll; it never loses work, so the doorbell can
be a plain Redis list without acknowledgements.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Protocol

from app.core.logging import get_logger

log = get_logger(__name__)

WAKE_KEY = "runs:wake"
BLOCK_SLICE_S = 2  # well below redis-py's default 5 s socket timeout


class Doorbell(Protocol):
    async def ring(self) -> None: ...
    async def wait(self, timeout_s: float) -> None:
        """Return when rung or after `timeout_s`, whichever comes first."""
        ...


class MemoryDoorbell:
    """In-process doorbell (tests, and api + worker in one process)."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    async def ring(self) -> None:
        self._event.set()

    async def wait(self, timeout_s: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._event.wait(), timeout_s)
        self._event.clear()


class RedisDoorbell:
    def __init__(self, client: Any, key: str = WAKE_KEY) -> None:
        self.client = client
        self.key = key

    async def ring(self) -> None:
        try:
            await self.client.lpush(self.key, "1")
            await self.client.ltrim(self.key, 0, 99)  # rings coalesce; keep the list bounded
        except Exception as exc:  # the worker's poll picks the work up anyway
            log.warning("dispatch.ring_failed", error=type(exc).__name__)

    async def wait(self, timeout_s: float) -> None:
        # Block in short slices: a BLPOP as long as the client's socket timeout (redis-py's default is
        # 5 s) times out on the socket instead of returning. BLPOP takes whole seconds; 0 is forever.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while (remaining := deadline - loop.time()) > 0:
            try:
                if await self.client.blpop([self.key], timeout=max(1, min(BLOCK_SLICE_S, round(remaining)))):
                    await self.client.delete(self.key)  # one look serves every ring so far
                    return
            except Exception as exc:
                log.warning("dispatch.wait_failed", error=type(exc).__name__)
                await asyncio.sleep(max(0.0, deadline - loop.time()))
                return
