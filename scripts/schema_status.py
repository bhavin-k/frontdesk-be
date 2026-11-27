"""Read-only check: compare the configured database with the tables the code expects.

Run from the backend folder: uv run --frozen python scripts/schema_status.py
It reads backend/.env, connects with the worker role and changes nothing.
"""

from sqlalchemy import create_engine, pool, text

from recruitment.adapters.db import (  # noqa: F401 - register every table
    automation,
    better_auth,
    careers,
    communications,
    interviews,
    matching,
    offers,
    openings,
    phase2,
    ranking,
    screening,
    workspace,
)
from recruitment.adapters.db.models import Base
from recruitment.core.config import Settings


def main() -> None:
    settings = Settings()  # type: ignore[call-arg]
    engine = create_engine(
        settings.worker_database_url.get_secret_value(),
        poolclass=pool.NullPool,
        hide_parameters=True,
    )
    missing_tables: list[str] = []
    missing_columns: list[str] = []
    with engine.connect() as connection:
        try:
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            print(f"Database revision: {revision}")
        except Exception:
            connection.rollback()
            print("Database revision: not readable with the worker role")
        # One catalogue query instead of a round trip per table (remote databases are slow).
        rows = connection.execute(
            text(
                "SELECT c.relname, a.attname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public' "
                "LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 "
                "AND NOT a.attisdropped WHERE c.relkind IN ('r', 'p')"
            )
        )
        present: dict[str, set[str]] = {}
        for table_name, column_name in rows:
            present.setdefault(table_name, set()).add(column_name)
    for table in sorted(Base.metadata.tables.values(), key=lambda t: t.name):
        if table.name not in present:
            missing_tables.append(table.name)
            continue
        missing_columns.extend(
            f"{table.name}.{column.name}"
            for column in table.columns
            if column.name not in present[table.name]
        )
    engine.dispose()
    print(f"Tables checked: {len(Base.metadata.tables)}")
    print("Missing tables:", ", ".join(missing_tables) or "none")
    print("Missing columns:", ", ".join(missing_columns) or "none")
    if missing_tables or missing_columns:
        print("The database is behind the code. Apply the pending migrations (see docs).")


if __name__ == "__main__":
    main()
