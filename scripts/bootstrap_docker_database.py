"""Install or upgrade the shared local Frontdesk database."""

import os
from pathlib import Path
from urllib.parse import quote

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.rows import dict_row

SCHEMA_DIRECTORY = Path(__file__).resolve().parents[1] / "database" / "frontdesk"


def migration_url() -> str:
    if url := os.environ.get("RECRUITMENT_MIGRATION_DATABASE_URL"):
        return url
    password = quote(os.environ["FRONTDESK_POSTGRES_PASSWORD"], safe="")
    database = quote(os.environ["POSTGRES_DB"], safe="")
    return f"postgresql+psycopg://frontdesk_owner:{password}@frontdesk-postgres/{database}"


def limit_waits(connection: psycopg.Connection) -> None:
    """Fail a re-run on a live database instead of queueing: a waiting DDL lock blocks traffic."""
    connection.execute("SET lock_timeout = '10s'")
    connection.execute("SET statement_timeout = '5min'")


def ensure_runtime_role(connection: psycopg.Connection, name: str, password: str) -> None:
    if connection.execute("SELECT FROM pg_roles WHERE rolname = %s", (name,)).fetchone() is None:
        connection.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD {}"
            ).format(sql.Identifier(name), sql.Literal(password))
        )


def main() -> None:
    migration = migration_url()
    os.environ["RECRUITMENT_MIGRATION_DATABASE_URL"] = migration
    owner_url = migration.replace("postgresql+psycopg://", "postgresql://", 1)
    roles = {
        "recruitment_auth": ("RECRUITMENT_DB_AUTH_PASSWORD", "auth_sessions"),
        "frontdesk_recruitment": ("FRONTDESK_PHASE2_PASSWORD", "workflow_jobs"),
        "frontdesk_voice": ("FRONTDESK_VOICE_PASSWORD", "call_attempts"),
    }
    with psycopg.connect(owner_url, autocommit=True, connect_timeout=5) as connection:
        connection.execute("SELECT pg_advisory_lock(13068, 2)")
        limit_waits(connection)
        namespace = connection.execute("SELECT to_regnamespace('frontdesk')").fetchone()
        if namespace == (None,):
            connection.execute(
                (SCHEMA_DIRECTORY / "001_initial.sql").read_text(encoding="utf-8-sig"),
                prepare=False,
            )

        for name, (key, _) in roles.items():
            ensure_runtime_role(connection, name, os.environ[key])
        for filename in (
            "002_voice_trace.sql",
            "003_recruitment_access.sql",
            "004_archive_match_cleanup.sql",
            "005_ats.sql",
            "006_voice_access.sql",
            "007_screening_information.sql",
            "008_ats_interview_readiness.sql",
            "009_remove_better_auth.sql",
            "010_shared_identity.sql",
            "011_question_bank_revision.sql",
            "012_hr_review.sql",
            "013_screening_retries.sql",
            "014_intake_reliability.sql",
            "015_auth_tokens.sql",
            "016_dial_outcomes.sql",
            "017_voice_privacy.sql",
            "018_privacy.sql",
            "019_least_privilege.sql",
            "020_mailbox_health.sql",
            "021_voice_settings.sql",
            "022_member_invites.sql",
        ):
            connection.execute(
                (SCHEMA_DIRECTORY / filename).read_text(encoding="utf-8-sig"), prepare=False
            )
        connection.execute(
            """INSERT INTO frontdesk.tenants (slug, name)
               VALUES ('standalone-voice-fixture', 'Frontdesk Voice Development')
               ON CONFLICT (slug) DO NOTHING"""
        )
        connection.execute("CREATE SCHEMA IF NOT EXISTS ats_checkpoints")
        connection.execute("GRANT USAGE ON SCHEMA ats_checkpoints TO frontdesk_recruitment")
        with psycopg.connect(
            owner_url,
            autocommit=True,
            row_factory=dict_row,
            options="-c search_path=ats_checkpoints,public",
        ) as checkpointer:
            limit_waits(checkpointer)
            PostgresSaver(checkpointer).setup()
            checkpointer.execute(
                """GRANT SELECT, INSERT, UPDATE, DELETE ON ats_checkpoints.checkpoints,
                   ats_checkpoints.checkpoint_blobs, ats_checkpoints.checkpoint_writes
                   TO frontdesk_recruitment"""
            )

    for name, (key, table) in roles.items():
        try:
            with psycopg.connect(
                owner_url, user=name, password=os.environ[key], connect_timeout=5
            ) as runtime:
                runtime.execute(
                    sql.SQL("SELECT id FROM frontdesk.{} LIMIT 0").format(sql.Identifier(table))
                )
        except psycopg.OperationalError:
            raise SystemExit(f"Check the existing {key} in .env.docker.") from None


if __name__ == "__main__":
    main()
