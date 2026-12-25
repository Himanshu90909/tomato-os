"""Alembic environment. DATABASE_URL may be a libpq/asyncpg style URL; we normalise to psycopg3."""
from __future__ import annotations

import os
import re

from alembic import context
from sqlalchemy import create_engine, pool

from tomato.orm.models import Base

config = context.config
target_metadata = Base.metadata


def db_url() -> str:
    url = os.environ.get("DATABASE_URL") or "postgresql://tomato:tomato@127.0.0.1:5432/tomato"
    return re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg://", url)


def run_migrations_offline() -> None:
    context.configure(url=db_url(), target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(db_url(), poolclass=pool.NullPool)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
