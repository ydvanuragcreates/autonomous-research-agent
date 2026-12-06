"""Database engine and migrations."""

from __future__ import annotations

import asyncio

from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import BACKEND_ROOT


def make_engine(database_url: str, *, pool_size: int = 5) -> AsyncEngine:
    return create_async_engine(database_url, pool_size=pool_size, pool_pre_ping=True)


def sync_url(database_url: str) -> str:
    """Alembic runs with sync psycopg (works on every platform's event loop, since it uses none)."""
    scheme, sep, rest = database_url.partition("://")
    return f"{scheme.split('+', 1)[0]}+psycopg{sep}{rest}"


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
    cfg.attributes["database_url"] = sync_url(database_url)
    return cfg


async def migrate(database_url: str) -> None:
    await asyncio.to_thread(command.upgrade, alembic_config(database_url), "head")
