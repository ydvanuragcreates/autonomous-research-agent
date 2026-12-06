"""Builds providers and the gateway from settings. The only place that knows which adapters exist."""

from __future__ import annotations

from app.core.config import Settings
from app.core.logging import get_logger
from app.llm.base import LLMProvider
from app.llm.config import ModelsConfig, load_models_config
from app.llm.gateway import LLMGateway

log = get_logger(__name__)


def build_providers(settings: Settings, config: ModelsConfig) -> dict[str, LLMProvider]:
    needed = {p.provider for p in config.profiles.values()}
    providers: dict[str, LLMProvider] = {}

    if "ollama" in needed:
        from app.llm.providers.ollama import OllamaProvider

        providers["ollama"] = OllamaProvider(settings.ollama_base_url)

    if "anthropic" in needed:
        if settings.anthropic_api_key is None:
            log.warning("llm.provider_disabled", provider="anthropic", reason="ANTHROPIC_API_KEY not set")
        else:
            from app.llm.providers.anthropic import AnthropicProvider

            providers["anthropic"] = AnthropicProvider(
                settings.anthropic_api_key.get_secret_value(), base_url=settings.anthropic_base_url
            )

    if "openai" in needed:
        if settings.openai_api_key is None:
            log.warning("llm.provider_disabled", provider="openai", reason="OPENAI_API_KEY not set")
        else:
            from app.llm.providers.openai import OpenAIProvider

            providers["openai"] = OpenAIProvider(
                settings.openai_api_key.get_secret_value(), base_url=settings.openai_base_url
            )

    unknown = needed - {"ollama", "anthropic", "openai"}
    for name in sorted(unknown):
        log.warning("llm.provider_unsupported", provider=name)
    return providers


def build_gateway(settings: Settings) -> LLMGateway:
    config = load_models_config(settings.models_config_path)
    return LLMGateway(config, build_providers(settings, config), default_profile=settings.llm_profile)
