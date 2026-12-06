from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.container import Container

_bearer = HTTPBearer(auto_error=False)


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


async def require_auth(
    request: Request,
    container: Annotated[Container, Depends(get_container)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    """Single-user dev token. Production refuses to start without one (see main.create_app).
    Failures are audited (method and path only: never the supplied token or the client address)."""
    expected = container.settings.api_token
    if expected is None:
        return
    supplied = credentials.credentials if credentials else ""
    if not secrets.compare_digest(supplied.encode(), expected.get_secret_value().encode()):
        await container.runs.audit(
            "anonymous",
            "auth.failed",
            None,
            {"method": request.method, "path": request.url.path, "token_supplied": bool(supplied)},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


ContainerDep = Annotated[Container, Depends(get_container)]
