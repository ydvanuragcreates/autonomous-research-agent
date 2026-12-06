"""Worker process: executes research runs queued by the api (ADR-0013).

    RUN_ROLE=worker uv run python -m app.worker

It builds the same container as the api (model gateway, MCP tools, Postgres, Redis), then serves until
SIGINT/SIGTERM. On shutdown, active runs are suspended, not cancelled: they stay `running` in the store,
and the next worker resumes them from their checkpoints.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

from app.core.config import Settings, get_settings
from app.core.container import build_container
from app.core.logging import configure_logging, get_logger

log = get_logger(__name__)


async def run_worker(settings: Settings, stop: asyncio.Event) -> None:
    if settings.run_role != "worker":
        settings = settings.model_copy(update={"run_role": "worker"})
    container = build_container(settings)
    await container.start()
    name, profile = container.gateway.resolve()
    log.info("worker.started", default_profile=name, model=profile.model)
    try:
        await container.runs.serve(stop, poll_s=settings.worker_poll_s)
    finally:
        await container.aclose()
        log.info("worker.stopped")


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)

    async def serve() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # Windows: Ctrl+C raises instead
                loop.add_signal_handler(sig, stop.set)
        await run_worker(settings, stop)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve())


if __name__ == "__main__":
    main()
