"""Phase 1 API surface: health, models, tools and a synchronous dev endpoint for the agent loop.

`POST /agent/runs` runs to completion inside the request. It is a development endpoint that is
replaced by the asynchronous sessions/runs API with SSE events (docs/api-design.md) in Phases 3 to 5.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import ContainerDep, require_auth
from app.core.logging import get_logger
from app.llm.errors import (
    AuthError,
    CapabilityError,
    InvalidRequestError,
    LLMError,
    ProviderNotConfiguredError,
)
from app.mcp.manager import ServerStatus
from app.orchestration.agent_loop import AgentLimits, AgentResult, run_agent

log = get_logger(__name__)
READY_TIMEOUT_S = 3.0

health_router = APIRouter(tags=["health"])
router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_auth)])


@health_router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@health_router.get("/ready")
async def ready(container: ContainerDep) -> dict[str, Any]:
    """Ready when the default model provider and every configured storage backend answer."""
    gateway = container.gateway
    name, profile = gateway.resolve()
    provider = gateway.providers.get(profile.provider)
    checks: dict[str, bool] = {"llm": await provider.ping() if provider else False}
    for backend, probe in container.checks.items():
        try:
            async with asyncio.timeout(READY_TIMEOUT_S):
                await probe()
            checks[backend] = True
        except Exception:  # reported as not ready; the reason is in the server log
            log.warning("ready.check_failed", backend=backend, exc_info=True)
            checks[backend] = False
    body: dict[str, Any] = {"default_profile": name, "provider": profile.provider, "checks": checks}
    if not all(checks.values()):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=body)
    return {"status": "ready", **body}


class ModelProfileOut(BaseModel):
    name: str
    provider: str
    model: str
    available: bool
    is_default: bool
    capabilities: dict[str, Any]


@router.get("/models", response_model=list[ModelProfileOut])
async def list_models(container: ContainerDep) -> list[ModelProfileOut]:
    gw = container.gateway
    return [
        ModelProfileOut(
            name=name,
            provider=p.provider,
            model=p.model,
            available=gw.is_available(name),
            is_default=name == gw.default_profile,
            capabilities=p.capabilities.model_dump(),
        )
        for name, p in gw.config.profiles.items()
    ]


class ToolOut(BaseModel):
    qualified_name: str
    server: str
    source: str
    description: str
    permission: str
    enabled: bool
    available: bool
    input_schema: dict[str, Any]


@router.get("/tools", response_model=list[ToolOut])
async def list_tools(container: ContainerDep) -> list[ToolOut]:
    return [
        ToolOut(**h.descriptor.model_dump(include=set(ToolOut.model_fields)))
        for h in container.registry.all()
    ]


class RefreshResult(BaseModel):
    servers: dict[str, str | None]  # server -> error message, None on success
    tool_count: int


@router.post("/tools/refresh", response_model=RefreshResult)
async def refresh_tools(container: ContainerDep) -> RefreshResult:
    outcome = await container.mcp.refresh_all()
    return RefreshResult(servers=outcome, tool_count=len(container.registry.all()))


@router.get("/mcp/servers", response_model=list[ServerStatus])
async def list_mcp_servers(container: ContainerDep) -> list[ServerStatus]:
    return container.mcp.statuses()


class AgentRunRequest(BaseModel):
    objective: str = Field(min_length=1, max_length=8000)
    profile: str | None = Field(default=None, description="Model profile name from /models")
    max_steps: int | None = Field(default=None, ge=1, le=50)


@router.post("/agent/runs", response_model=AgentResult)
async def create_agent_run(body: AgentRunRequest, container: ContainerDep) -> AgentResult:
    settings = container.settings
    if body.profile is not None and body.profile not in container.gateway.config.profiles:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown profile '{body.profile}'")
    limits = AgentLimits(
        max_steps=body.max_steps or settings.agent_max_steps,
        max_tool_calls=settings.agent_max_tool_calls,
    )
    try:
        return await run_agent(
            body.objective,
            gateway=container.gateway,
            registry=container.registry,
            executor=container.executor,
            limits=limits,
            profile=body.profile,
        )
    except ProviderNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except (CapabilityError, InvalidRequestError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except AuthError as exc:
        # Our credentials to the provider failed: a server-side configuration problem.
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "LLM provider rejected credentials") from exc
    except LLMError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"LLM provider error: {exc}") from exc
