"""Alembic environment. Usage: `uv run alembic upgrade head` (reads DATABASE_URL from settings)."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool

from app.persistence.models import Base

config = context.config
url = config.attributes.get("database_url")
if url is None:
    from app.core.config import get_settings
    from app.persistence.db import sync_url

    settings = get_settings()
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set")
    url = sync_url(settings.database_url.get_secret_value())

target_metadata = Base.metadata


def include_object(obj: object, name: str | None, type_: str, reflected: bool, compare_to: object) -> bool:
    """Ignore tables we do not model (LangGraph's checkpoint tables are managed by the checkpointer)."""
    return not (type_ == "table" and reflected and compare_to is None)


def run_migrations() -> None:
    if context.is_offline_mode():
        context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata, include_object=include_object
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations()
