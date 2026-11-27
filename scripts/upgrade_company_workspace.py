"""Check or upgrade the configured project DB, without using disposable local DB credentials."""

import argparse
import json
import os
from pathlib import Path

from dotenv import dotenv_values
from migrate import upgrade_database
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def target(value: str) -> tuple[str, str | None, int]:
    url = make_url(value)
    return (url.host or "").replace("-pooler", ""), url.database, url.port or 5432


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="Apply reviewed migrations to this database"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    values = {**dotenv_values(root / ".env"), **os.environ}
    migration_url = values.get("RECRUITMENT_MIGRATION_DATABASE_URL")
    if not migration_url:
        raise ValueError("MIGRATION_URL_REQUIRED")
    for name in (
        "DATABASE_URL",
        "AUTH_DATABASE_URL",
        "WORKER_DATABASE_URL",
        "DISPATCHER_DATABASE_URL",
    ):
        url = values.get(f"RECRUITMENT_{name}")
        if not url or target(url) != target(migration_url):
            raise ValueError("DATABASE_TARGET_MISMATCH")
    engine = create_engine(
        migration_url, hide_parameters=True, connect_args={"connect_timeout": 10}
    )
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            version = connection.scalar(text("SELECT version_num FROM alembic_version"))
            duplicate_mailboxes = connection.scalar(
                text(
                    "SELECT count(*) FROM (SELECT tenant_id FROM mailbox_connections "
                    "WHERE status<>'disconnected' GROUP BY tenant_id HAVING count(*)>1) conflicts"
                )
            )
            running = connection.scalar(
                text(
                    "SELECT count(*) FROM job_runs WHERE state='running' AND lease_expires_at>now()"
                )
            )
            print(
                json.dumps(
                    {
                        "revision": version,
                        "multiple_mailbox_companies": duplicate_mailboxes,
                        "running_jobs": running,
                        "target_matches_project": True,
                    }
                )
            )
        if args.apply:
            if duplicate_mailboxes:
                raise ValueError("CHOOSE_ONE_COMPANY_MAILBOX_FIRST")
            if running:
                raise ValueError("STOP_WORKERS_BEFORE_SCHEMA_UPGRADE")
            os.environ["RECRUITMENT_MIGRATION_DATABASE_URL"] = migration_url
            upgrade_database()
            print(json.dumps({"migrations": "applied"}))
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        # Only the explicit local validation codes are exposed, never connection strings.
        safe = (
            str(error)
            if str(error)
            in {
                "MIGRATION_URL_REQUIRED",
                "DATABASE_TARGET_MISMATCH",
                "CHOOSE_ONE_COMPANY_MAILBOX_FIRST",
                "STOP_WORKERS_BEFORE_SCHEMA_UPGRADE",
            }
            else "INVALID_CONFIGURATION"
        )
        print(json.dumps({"upgrade": "not_applied", "code": safe}))
        raise SystemExit(1) from None
    except Exception as error:
        print(json.dumps({"upgrade": "failed", "error_type": type(error).__name__}))
        raise SystemExit(1) from None
