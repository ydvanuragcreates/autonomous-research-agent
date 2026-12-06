"""Application settings.

All runtime configuration comes from environment variables (or a `.env` file). Secrets are typed as
`SecretStr` so they are never printed by accident in logs, reprs, or error messages.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(BACKEND_ROOT.parent / ".env", BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "console"

    # Single-user dev auth until real auth lands. When unset, the API is open (development only).
    api_token: SecretStr | None = None

    # LLM configuration
    models_config_path: Path = BACKEND_ROOT / "config" / "models.yaml"
    llm_profile: str | None = Field(default=None, description="Overrides default_profile from models.yaml")
    ollama_base_url: str = "http://localhost:11434"
    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str | None = None
    openai_api_key: SecretStr | None = None
    openai_base_url: str | None = None  # unset: https://api.openai.com/v1; or any compatible endpoint

    # MCP
    mcp_enabled: bool = True
    mcp_config_path: Path = BACKEND_ROOT / "config" / "mcp_servers.yaml"
    research_config_path: Path = BACKEND_ROOT / "config" / "research.yaml"
    mcp_startup_wait_s: float = Field(default=10.0, ge=0)

    # Research runs
    max_concurrent_runs: int = Field(default=2, ge=1, le=32)
    # Process role (ADR-0013): "inline" executes runs in this process; "api" only queues them for a
    # "worker" process (`python -m app.worker`). api and worker need DATABASE_URL and REDIS_URL.
    run_role: Literal["inline", "api", "worker"] = "inline"
    worker_poll_s: float = Field(default=5.0, ge=1, le=60)

    # Persistence (Phase 5). Unset -> in-memory backends (tests, Docker-free development).
    # Example: postgresql+asyncpg://agent:agent-dev-only@127.0.0.1:55432/agent
    database_url: SecretStr | None = None
    redis_url: SecretStr | None = None  # e.g. redis://127.0.0.1:56379/0
    db_auto_migrate: bool = True  # apply Alembic migrations at startup
    auto_resume_runs: bool = True  # resume queued/running runs left by a previous process
    tool_cache_ttl_s: int = Field(default=24 * 3600, ge=60)

    # Actions (Phase 6): first-party file tool, rooted here. Writes always need human approval.
    agent_workspace_dir: Path | None = None  # unset or empty: <repo>/workspace
    max_actions_per_run: int = Field(default=3, ge=0, le=10)

    # Report export (Phase 7): directory with DejaVuSans*.ttf for PDF; unset: system fonts are tried.
    report_pdf_font_dir: Path | None = None

    # LangSmith tracing (optional). Payloads are redacted and shortened before they are sent.
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr | None = None
    langsmith_project: str = "research-agent"
    langsmith_endpoint: str | None = None

    # Agent limits (per run)
    agent_max_steps: int = Field(default=8, ge=1, le=50)
    agent_max_tool_calls: int = Field(default=20, ge=1, le=500)
    tool_timeout_s: float = Field(default=30.0, gt=0)

    @field_validator(
        "api_token",
        "anthropic_api_key",
        "openai_api_key",
        "openai_base_url",
        "langsmith_api_key",
        "database_url",
        "redis_url",
        "llm_profile",
        "anthropic_base_url",
        "langsmith_endpoint",
        "agent_workspace_dir",
        "report_pdf_font_dir",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def workspace_dir(self) -> Path:
        return self.agent_workspace_dir or BACKEND_ROOT.parent / "workspace"


@lru_cache
def get_settings() -> Settings:
    return Settings()
