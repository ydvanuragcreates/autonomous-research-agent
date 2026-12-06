"""Fixtures for tests against real Postgres and Redis (`docker compose up -d`).

They use a separate database (`agent_test`, created on first use) and Redis DB 15, and are skipped,
not failed, when the services are unreachable. Override with TEST_DATABASE_URL / TEST_REDIS_URL.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

ADMIN_URL = os.environ.get(
    "TEST_DATABASE_ADMIN_URL", "postgresql://agent:agent-dev-only@127.0.0.1:55432/agent"
)
DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://agent:agent-dev-only@127.0.0.1:55432/agent_test"
)
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:56379/15")

pytestmark = pytest.mark.integration


async def _ensure_database() -> None:
    import asyncpg

    name = DATABASE_URL.rsplit("/", 1)[1]
    conn = await asyncpg.connect(ADMIN_URL, timeout=3)
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


@pytest.fixture
async def database_url() -> str:
    try:
        await _ensure_database()
    except (OSError, TimeoutError) as exc:
        pytest.skip(f"Postgres unavailable ({type(exc).__name__}); run `docker compose up -d`")
    from app.persistence.db import migrate

    await migrate(DATABASE_URL)
    await _truncate()
    return DATABASE_URL


async def _truncate() -> None:
    """Every test starts from empty tables (the database is dedicated to tests)."""
    import asyncpg

    conn = await asyncpg.connect(DATABASE_URL.replace("+asyncpg", ""), timeout=3)
    try:
        tables = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            " AND tablename <> 'checkpoint_migrations'"
        )
        if tables:
            names = ", ".join(f'"{t["tablename"]}"' for t in tables)
            await conn.execute(f"TRUNCATE {names} CASCADE")
    finally:
        await conn.close()


@pytest.fixture
async def redis_client() -> AsyncIterator[object]:
    import redis.asyncio as redis

    client = redis.from_url(REDIS_URL)
    try:
        await client.ping()
    except (OSError, redis.ConnectionError) as exc:
        await client.aclose()
        pytest.skip(f"Redis unavailable ({type(exc).__name__}); run `docker compose up -d`")
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()
