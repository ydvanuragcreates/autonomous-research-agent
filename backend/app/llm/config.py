"""Model profiles, role routing and pricing, loaded from `config/models.yaml`.

A *profile* names a (provider, model, capabilities, params) combination. Orchestration code asks
for a *role* ("plan", "extract", …) or a profile name, never for a vendor model id, so switching
models is a config change.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator

from app.llm.types import ModelCapabilities, Usage


class ModelParams(BaseModel):
    temperature: float | None = None
    max_tokens: int | None = None
    timeout_s: float = 120.0
    options: dict[str, Any] = Field(default_factory=dict)


class ModelProfile(BaseModel):
    provider: str
    model: str
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    params: ModelParams = Field(default_factory=ModelParams)


class Price(BaseModel):
    """USD per one million tokens."""

    input: Decimal
    output: Decimal
    cached_input: Decimal | None = None


class ModelsConfig(BaseModel):
    default_profile: str
    profiles: dict[str, ModelProfile]
    roles: dict[str, str] = Field(default_factory=dict)  # role -> profile name
    pricing: dict[str, Price] = Field(default_factory=dict)  # "provider/model" or "provider/*"

    @model_validator(mode="after")
    def _check_references(self) -> ModelsConfig:
        if self.default_profile not in self.profiles:
            raise ValueError(f"default_profile '{self.default_profile}' is not a defined profile")
        for role, profile in self.roles.items():
            if profile not in self.profiles:
                raise ValueError(f"role '{role}' references unknown profile '{profile}'")
        return self

    def price_for(self, provider: str, model: str) -> Price | None:
        return self.pricing.get(f"{provider}/{model}") or self.pricing.get(f"{provider}/*")

    def cost_usd(self, provider: str, model: str, usage: Usage) -> Decimal | None:
        """Estimated cost, or None when the model has no configured price (unknown, not zero)."""
        price = self.price_for(provider, model)
        if price is None:
            return None
        cached = min(usage.cached_input_tokens, usage.input_tokens)
        cached_rate = price.cached_input if price.cached_input is not None else price.input
        million = Decimal(1_000_000)
        return (
            Decimal(usage.input_tokens - cached) * price.input
            + Decimal(cached) * cached_rate
            + Decimal(usage.output_tokens) * price.output
        ) / million


def load_models_config(path: Path) -> ModelsConfig:
    with path.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return ModelsConfig.model_validate(raw)
