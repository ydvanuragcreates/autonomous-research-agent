"""LLM gateway: the single entry point orchestration code uses to call a model.

Responsibilities:
- Resolve a role or profile name to a configured provider + model.
- Check capabilities before calling (e.g. no tools on a model without tool support).
- Retry retryable failures with exponential backoff + jitter, honouring Retry-After.
- Record usage and estimated cost for every call, successful or not.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from app.core.logging import get_logger
from app.core.tracing import traced_llm_call
from app.llm.base import LLMProvider
from app.llm.config import ModelProfile, ModelsConfig
from app.llm.errors import CapabilityError, LLMError, ProviderNotConfiguredError
from app.llm.types import LLMRequest, LLMResponse, Message, ToolSpec
from app.llm.usage import LLMCallRecord, UsageTracker

log = get_logger(__name__)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_s: float = 1.0
    max_delay_s: float = 30.0

    def delay_for(self, attempt: int, retry_after_s: float | None) -> float:
        if retry_after_s is not None:
            return min(float(retry_after_s), self.max_delay_s)
        backoff: float = self.base_delay_s * (2 ** (attempt - 1))
        jitter: float = 0.5 + random.random() / 2  # noqa: S311 - jitter, not crypto
        return min(backoff, self.max_delay_s) * jitter


class LLMGateway:
    def __init__(
        self,
        config: ModelsConfig,
        providers: Mapping[str, LLMProvider],
        *,
        default_profile: str | None = None,
        retry: RetryPolicy | None = None,
    ) -> None:
        if default_profile is not None and default_profile not in config.profiles:
            raise ValueError(f"Unknown profile '{default_profile}'")
        self.config = config
        self.providers = dict(providers)
        self.default_profile = default_profile or config.default_profile
        self.retry = retry or RetryPolicy()

    def resolve(self, *, profile: str | None = None, role: str | None = None) -> tuple[str, ModelProfile]:
        name = profile or (self.config.roles.get(role) if role else None) or self.default_profile
        if name not in self.config.profiles:
            raise ValueError(f"Unknown profile '{name}'")
        return name, self.config.profiles[name]

    def is_available(self, profile_name: str) -> bool:
        return self.config.profiles[profile_name].provider in self.providers

    async def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolSpec] | None = None,
        tool_choice: Literal["auto", "none"] = "auto",
        response_schema: dict[str, Any] | None = None,
        profile: str | None = None,
        role: str | None = None,
        usage: UsageTracker | None = None,
        node: str = "",
    ) -> LLMResponse:
        profile_name, p = self.resolve(profile=profile, role=role)
        provider = self.providers.get(p.provider)
        if provider is None:
            raise ProviderNotConfiguredError(
                f"Provider '{p.provider}' for profile '{profile_name}' is not configured "
                "(missing credentials?)",
                provider=p.provider,
            )
        if tools and not p.capabilities.tools:
            raise CapabilityError(
                f"Profile '{profile_name}' ({p.model}) does not support tool calling",
                provider=p.provider,
            )
        if response_schema is not None and not p.capabilities.json_schema:
            raise CapabilityError(
                f"Profile '{profile_name}' ({p.model}) does not support schema-constrained output",
                provider=p.provider,
            )

        self._warn_if_near_context_limit(profile_name, p, messages, tools)
        request = LLMRequest(
            model=p.model,
            messages=messages,
            tools=tools or None,
            tool_choice=tool_choice,
            response_schema=response_schema,
            temperature=p.params.temperature,
            max_tokens=p.params.max_tokens,
            timeout_s=p.params.timeout_s,
            options=p.params.options,
        )

        started = time.perf_counter()
        attempt = 0
        while True:
            attempt += 1
            try:
                response: LLMResponse = await traced_llm_call(
                    provider.complete, request, provider=p.provider, model=p.model, node=node
                )
                break
            except LLMError as exc:
                retry = exc.retryable and attempt < self.retry.max_attempts
                log.warning(
                    "llm.call_failed",
                    provider=p.provider,
                    model=p.model,
                    node=node,
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    error=str(exc)[:500],
                    will_retry=retry,
                )
                if not retry:
                    if usage is not None:
                        usage.record(
                            LLMCallRecord(
                                node=node,
                                provider=p.provider,
                                model=p.model,
                                latency_ms=int((time.perf_counter() - started) * 1000),
                                attempts=attempt,
                                status="error",
                                error_type=type(exc).__name__,
                            )
                        )
                    raise
                await asyncio.sleep(self.retry.delay_for(attempt, exc.retry_after_s))

        cost = self.config.cost_usd(p.provider, p.model, response.usage)
        if usage is not None:
            usage.record(
                LLMCallRecord(
                    node=node,
                    provider=response.provider,
                    model=response.model,
                    usage=response.usage,
                    cost_usd=cost,
                    latency_ms=response.latency_ms,
                    attempts=attempt,
                )
            )
        log.info(
            "llm.call",
            provider=response.provider,
            model=response.model,
            node=node,
            stop_reason=response.stop_reason.value,
            tool_calls=len(response.tool_calls),
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            cost_usd=str(cost) if cost is not None else None,
            latency_ms=response.latency_ms,
            attempts=attempt,
        )
        return response

    @staticmethod
    def _warn_if_near_context_limit(
        profile_name: str, p: ModelProfile, messages: list[Message], tools: list[ToolSpec] | None
    ) -> None:
        """Rough guard (~4 chars/token). Ollama silently drops the start of an over-long prompt, so
        a warning in the logs is the only visible symptom otherwise."""
        context = int(p.params.options.get("num_ctx") or p.capabilities.context_window)
        chars = sum(len(m.content) + sum(len(str(c.arguments)) for c in m.tool_calls) for m in messages)
        chars += sum(len(t.description) + len(str(t.parameters)) for t in tools or [])
        estimated = chars // 4
        if estimated > context * 0.85:
            log.warning(
                "llm.context_near_limit",
                profile=profile_name,
                estimated_tokens=estimated,
                context_tokens=context,
            )

    async def aclose(self) -> None:
        for provider in self.providers.values():
            await provider.aclose()
