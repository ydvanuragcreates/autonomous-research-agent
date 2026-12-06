"""Research engine settings, loaded from config/research.yaml (all keys optional)."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from app.orchestration.state import SourceType


class DomainRule(BaseModel):
    """Applies to a host equal to `domain` or ending in `.domain`."""

    domain: str
    source_type: SourceType
    score: float = Field(ge=0, le=1)


class ResearchConfig(BaseModel):
    # verification
    quote_match_threshold: float = Field(default=90.0, ge=50, le=100)
    min_quote_chars: int = Field(default=20, ge=5)
    subject_window_chars: int = Field(default=600, ge=0)
    # extraction
    max_pages_per_task: int = Field(default=3, ge=1, le=10)
    chunk_chars: int = Field(default=6000, ge=500)
    max_chunks_per_page: int = Field(default=2, ge=1, le=10)
    # scoring and coverage
    default_score: float = Field(default=0.5, ge=0, le=1)
    primary_score: float = Field(default=0.9, ge=0, le=1)
    covered_min_score: float = Field(default=0.5, ge=0, le=1)
    low_quality_penalty: float = Field(default=0.15, ge=0, le=1)
    low_quality_path_markers: list[str] = Field(
        default_factory=lambda: ["best-", "top-", "-vs-", "alternatives", "listicle", "ranked"]
    )
    deny_domains: list[str] = Field(default_factory=list)
    domain_rules: list[DomainRule] = Field(default_factory=list)


def load_research_config(path: Path | None) -> ResearchConfig:
    if path is None or not path.exists():
        return ResearchConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return ResearchConfig.model_validate(data)
