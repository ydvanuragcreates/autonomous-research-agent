"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.v1.approvals import router as approvals_router
from app.api.v1.observability import router as observability_router
from app.api.v1.routes import health_router, router
from app.api.v1.runs import router as runs_router
from app.api.v1.sessions import router as sessions_router
from app.core.config import Settings, get_settings
from app.core.container import Container, build_container
from app.core.logging import configure_logging, get_logger

log = get_logger(__name__)


def create_app(settings: Settings | None = None, *, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if settings.app_env == "production" and settings.api_token is None:
        raise RuntimeError("API_TOKEN must be set in production")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.container = container or build_container(settings)
        await app.state.container.start()
        name, profile = app.state.container.gateway.resolve()
        log.info("app.started", env=settings.app_env, default_profile=name, model=profile.model)
        try:
            yield
        finally:
            await app.state.container.aclose()
            log.info("app.stopped")

    app = FastAPI(title="Autonomous Research & Execution Agent", version="0.1.0", lifespan=lifespan)
    app.include_router(health_router)
    app.include_router(router)
    app.include_router(runs_router)
    app.include_router(sessions_router)
    app.include_router(approvals_router)
    app.include_router(observability_router)
    return app


app = create_app()
