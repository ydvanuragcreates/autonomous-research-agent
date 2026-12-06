"""Run event log.

`append` is synchronous because graph nodes emit events from plain callbacks; it assigns the sequence
number immediately. The Redis log writes in the background (one writer task per log) so a slow or
unavailable Redis never stalls a node; `flush` waits for pending writes.

Redis layout: one stream per run, `run:{id}:events`, with entry ids `{seq}-0`, so `Last-Event-ID`
and `?after=` map directly onto exclusive XRANGE reads. The sequence number is assigned in Redis by a
script (counter `run:{id}:seq`), because in split mode the api and the worker both append to a run's
stream. The `seq` that `append` returns is this process's estimate; the stored one is authoritative.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app.core.logging import get_logger

log = get_logger(__name__)

MAX_EVENTS_PER_RUN = 2000


class RunEvent(BaseModel):
    seq: int
    type: str
    ts: datetime
    data: dict[str, Any] = Field(default_factory=dict)


class EventLog(Protocol):
    def append(self, run_id: str, event_type: str, data: dict[str, Any]) -> RunEvent: ...
    async def read(self, run_id: str, after: int = 0, limit: int = 500) -> list[RunEvent]: ...
    async def prepare(self, run_id: str) -> None:
        """Load the run's last sequence number (after a restart) before appending to it."""
        ...

    async def flush(self) -> None: ...
    async def aclose(self) -> None: ...


class MemoryEventLog:
    def __init__(self, max_events: int = MAX_EVENTS_PER_RUN) -> None:
        self.max_events = max_events
        self._events: dict[str, list[RunEvent]] = defaultdict(list)
        self._seq: dict[str, int] = defaultdict(int)

    def append(self, run_id: str, event_type: str, data: dict[str, Any]) -> RunEvent:
        self._seq[run_id] += 1
        event = RunEvent(seq=self._seq[run_id], type=event_type, ts=datetime.now(UTC), data=data)
        events = self._events[run_id]
        events.append(event)
        if len(events) > self.max_events:
            del events[0]
        return event

    async def read(self, run_id: str, after: int = 0, limit: int = 500) -> list[RunEvent]:
        return [e for e in self._events.get(run_id, []) if e.seq > after][:limit]

    async def prepare(self, run_id: str) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


# KEYS: stream, counter. ARGV: maxlen, type, ts, data, ttl. Returns the assigned sequence number.
APPEND_SCRIPT = """
local seq = redis.call('INCR', KEYS[2])
if seq == 1 then
  local last = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
  if #last > 0 then
    seq = tonumber(string.match(last[1][1], '^(%d+)')) + 1
    redis.call('SET', KEYS[2], seq)
  end
end
redis.call('XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], seq .. '-0', 'type', ARGV[2], 'ts', ARGV[3], 'data', ARGV[4])
redis.call('EXPIRE', KEYS[1], ARGV[5])
redis.call('EXPIRE', KEYS[2], ARGV[5])
return seq
"""


class RedisEventLog:
    def __init__(
        self, client: Any, *, max_events: int = MAX_EVENTS_PER_RUN, ttl_s: int = 7 * 24 * 3600
    ) -> None:
        self.client = client
        self.max_events = max_events
        self.ttl_s = ttl_s
        self._seq: dict[str, int] = {}
        self._queue: asyncio.Queue[tuple[str, RunEvent]] = asyncio.Queue()
        self._writer: asyncio.Task[None] | None = None
        self._append = client.register_script(APPEND_SCRIPT)

    @staticmethod
    def key(run_id: str) -> str:
        return f"run:{run_id}:events"

    @staticmethod
    def seq_key(run_id: str) -> str:
        return f"run:{run_id}:seq"

    async def prepare(self, run_id: str) -> None:
        last = await self.client.xrevrange(self.key(run_id), count=1)
        self._seq[run_id] = int(_decode(last[0][0]).split("-")[0]) if last else 0

    def append(self, run_id: str, event_type: str, data: dict[str, Any]) -> RunEvent:
        seq = self._seq.get(run_id, 0) + 1
        self._seq[run_id] = seq
        event = RunEvent(seq=seq, type=event_type, ts=datetime.now(UTC), data=data)
        self._queue.put_nowait((run_id, event))
        if self._writer is None or self._writer.done():
            self._writer = asyncio.get_running_loop().create_task(self._write(), name="event-log-writer")
        return event

    async def _write(self) -> None:
        while not self._queue.empty():
            run_id, event = self._queue.get_nowait()
            try:
                seq = await self._append(
                    keys=[self.key(run_id), self.seq_key(run_id)],
                    args=[
                        self.max_events,
                        event.type,
                        event.ts.isoformat(),
                        json.dumps(event.data, default=str),
                        self.ttl_s,
                    ],
                )
                self._seq[run_id] = max(self._seq.get(run_id, 0), int(seq))
            except Exception as exc:
                log.warning("events.write_failed", run_id=run_id, seq=event.seq, error=type(exc).__name__)
            finally:
                self._queue.task_done()

    async def read(self, run_id: str, after: int = 0, limit: int = 500) -> list[RunEvent]:
        entries = await self.client.xrange(self.key(run_id), min=f"({after}-0" if after else "-", count=limit)
        events = []
        for entry_id, fields in entries:
            f = {_decode(k): _decode(v) for k, v in fields.items()}
            events.append(
                RunEvent(
                    seq=int(_decode(entry_id).split("-")[0]),
                    type=f["type"],
                    ts=datetime.fromisoformat(f["ts"]),
                    data=json.loads(f["data"]),
                )
            )
        return events

    async def flush(self) -> None:
        await self._queue.join()

    async def aclose(self) -> None:
        await self.flush()


def _decode(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)
