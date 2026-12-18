"""Alembic environment: the URL comes from code or from DATABASE_URL."""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine

from recruitment_assistant.config import DEFAULT_DATABASE_URL
from recruitment_assistant.db import normalize_database_url
from recruitment_assistant.models import Base

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    return normalize_database_url(
        config.attributes.get("url") or os.getenv("DATABASE_URL", "").strip() or DEFAULT_DATABASE_URL
    )


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url())
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
