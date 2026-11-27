"""Explicitly assign the first admin to an existing company after role migration."""

import argparse
import os
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from upgrade_company_workspace import target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True, type=UUID)
    parser.add_argument("--user", required=True, type=UUID)
    args = parser.parse_args()
    configured = {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}
    migration = configured.get("RECRUITMENT_MIGRATION_DATABASE_URL")
    application = configured.get("RECRUITMENT_DATABASE_URL")
    if not migration or not application or target(migration) != target(application):
        raise RuntimeError("Configure the schema-owner URL for this same project database first.")
    engine = create_engine(migration, hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
                {"scope": f"members:{args.tenant}"},
            )
            values = {"tenant": args.tenant, "user": args.user}
            if connection.scalar(
                text(
                    "SELECT count(*) FROM tenant_members WHERE tenant_id=:tenant AND role='admin'"
                ),
                values,
            ):
                raise RuntimeError(
                    "This company already has an administrator. Manage roles in the app."
                )
            changed = connection.execute(
                text(
                    "UPDATE tenant_members SET role='admin' "
                    "WHERE tenant_id=:tenant AND user_id=:user RETURNING id"
                ),
                values,
            ).first()
            if not changed:
                raise RuntimeError("The specified user is not an existing member of this company.")
        print("Assigned the explicitly selected existing member as company administrator.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(
            f"Administrator bootstrap failed ({type(error).__name__}). "
            "Check company membership and migration configuration."
        )
        raise SystemExit(1) from None
