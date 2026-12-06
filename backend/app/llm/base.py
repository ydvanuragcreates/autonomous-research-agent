"""The provider contract that every LLM adapter implements."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.llm.types import LLMRequest, LLMResponse


@runtime_checkable
class LLMProvider(Protocol):
    name: str

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Run one non-streaming completion. Raises `app.llm.errors.LLMError` subclasses."""
        ...

    async def ping(self) -> bool:
        """Cheap reachability check for readiness probes. Must not incur model cost."""
        ...

    async def aclose(self) -> None: ...
