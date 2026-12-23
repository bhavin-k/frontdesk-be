"""Inspect the configured shared Frontdesk database without modifying it."""

from recruitment.common.services.database import SharedDatabase
from recruitment.core.config import Settings


def main() -> None:
    settings = Settings.model_validate({})
    database = SharedDatabase(settings.phase2_database_url, local_docker=settings.local_docker)
    with database.transaction() as connection:
        rows = connection.execute(
            """SELECT schemaname,count(*) AS tables FROM pg_tables
               WHERE schemaname IN ('frontdesk','public','ats_checkpoints')
               GROUP BY schemaname ORDER BY schemaname"""
        ).fetchall()
        for row in rows:
            print(f"{row['schemaname']}: {row['tables']} tables")
        legacy = connection.execute(
            "SELECT EXISTS (SELECT FROM pg_tables WHERE schemaname='public') AS present"
        ).fetchone()
        if legacy and legacy["present"]:
            raise RuntimeError("The obsolete public recruitment tables are still installed.")


if __name__ == "__main__":
    main()
