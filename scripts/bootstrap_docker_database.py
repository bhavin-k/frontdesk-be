"""Upgrade the existing local recruitment and shared Frontdesk schemas."""

import os
from pathlib import Path

import psycopg
from migrate import upgrade_database
from psycopg import sql

SCHEMA_DIRECTORY = Path(__file__).resolve().parents[1] / "database" / "frontdesk"


def main() -> None:
    owner_url = os.environ["RECRUITMENT_MIGRATION_DATABASE_URL"].replace(
        "postgresql+psycopg://", "postgresql://", 1
    )
    password = os.environ["FRONTDESK_PHASE2_PASSWORD"]
    with psycopg.connect(owner_url, autocommit=True, connect_timeout=5) as connection:
        connection.execute("SELECT pg_advisory_lock(13068, 2)")
        upgrade_database()
        namespace = connection.execute("SELECT to_regnamespace('frontdesk')").fetchone()
        if namespace == (None,):
            connection.execute(
                (SCHEMA_DIRECTORY / "001_initial.sql").read_text(encoding="utf-8-sig"),
                prepare=False,
            )
        existing_role = connection.execute(
            "SELECT FROM pg_roles WHERE rolname = 'frontdesk_recruitment'"
        ).fetchone()
        if existing_role is None:
            connection.execute(
                sql.SQL(
                    "CREATE ROLE frontdesk_recruitment LOGIN NOSUPERUSER NOCREATEDB "
                    "NOCREATEROLE NOBYPASSRLS PASSWORD {}"
                ).format(sql.Literal(password))
            )
        for filename in (
            "002_voice_trace.sql",
            "003_recruitment_access.sql",
            "004_archive_match_cleanup.sql",
        ):
            connection.execute(
                (SCHEMA_DIRECTORY / filename).read_text(encoding="utf-8-sig"), prepare=False
            )

    try:
        with psycopg.connect(
            owner_url, user="frontdesk_recruitment", password=password, connect_timeout=5
        ) as runtime:
            runtime.execute("SELECT id FROM frontdesk.workflow_jobs LIMIT 0")
    except psycopg.OperationalError:
        raise SystemExit("Check the existing FRONTDESK_PHASE2_PASSWORD in .env.docker.") from None


if __name__ == "__main__":
    main()
