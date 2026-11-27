import os

from sqlalchemy import Connection, create_engine, pool

from alembic import context
from recruitment.adapters.db import (
    automation,  # noqa: F401 - register automation metadata
    better_auth,  # noqa: F401 - register auth table metadata
    careers,  # noqa: F401 - register public application metadata
    communications,  # noqa: F401 - register mail and usage metadata
    interviews,  # noqa: F401 - register interview metadata
    matching,  # noqa: F401 - register evaluation metadata
    offers,  # noqa: F401 - register offers metadata
    openings,  # noqa: F401 - register opening table metadata
    phase2,  # noqa: F401 - register intake table metadata
    ranking,  # noqa: F401 - register ranking metadata
    screening,  # noqa: F401 - register screening table metadata
    workspace,  # noqa: F401 - register company hiring metadata
)
from recruitment.adapters.db.models import Base

url = os.environ.get("RECRUITMENT_MIGRATION_DATABASE_URL")
if not url:
    raise RuntimeError("RECRUITMENT_MIGRATION_DATABASE_URL is required.")
if context.is_offline_mode():
    raise RuntimeError("Use an online migration to validate roles and PostgreSQL extensions.")


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


connection = context.config.attributes.get("connection")
if connection is not None:
    migrate(connection)
else:
    engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    try:
        with engine.connect() as connection:
            migrate(connection)
    finally:
        engine.dispose()
