"""Connections and bootstrap for the dedicated local database."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from psycopg import AsyncConnection, sql
from psycopg.rows import DictRow, dict_row

from voice_agent.core.config import FIXTURE_TENANT_SLUG, Settings

BASELINE_TABLE_COUNT = 26


class Database:
    """Open short async transactions for voice persistence."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncConnection[DictRow]]:
        """Commit a unit of work and release the connection after use."""
        connection = await AsyncConnection.connect(
            self._dsn,
            connect_timeout=4,
            options="-c search_path=frontdesk,public",
            row_factory=dict_row,
        )
        async with connection:
            yield connection

    async def ready(self) -> bool:
        """Check that the expected database objects are available to the runtime."""
        async with self.transaction() as connection:
            row = await (
                await connection.execute("""
                    SELECT to_regclass('frontdesk.workflow_jobs') IS NOT NULL
                       AND EXISTS (
                           SELECT 1 FROM information_schema.columns
                           WHERE table_schema = 'frontdesk'
                             AND table_name = 'call_attempts' AND column_name = 'trace'
                       )
                       AND EXISTS (
                           SELECT 1 FROM information_schema.columns
                           WHERE table_schema = 'frontdesk'
                             AND table_name = 'screening_items' AND column_name = 'grade_awards'
                       ) AS ready
                    """)
            ).fetchone()
        return bool(row and row["ready"])

    async def seeded(self) -> bool:
        """Check for the explicit test tenant before enabling work."""
        async with self.transaction() as connection:
            row = await (
                await connection.execute(
                    "SELECT 1 FROM tenants WHERE slug = %s",
                    (FIXTURE_TENANT_SLUG,),
                )
            ).fetchone()
        return row is not None


async def initialize_database(settings: Settings, schema_path: Path) -> None:
    """Apply the locked baseline once, verify it, then grant scoped runtime access."""
    owner_url = settings.secret_database_url(owner=True)
    if urlsplit(owner_url).username != "frontdesk_owner":
        raise ValueError("The migration requires the local frontdesk_owner login.")
    runtime_url = urlsplit(settings.secret_database_url())
    if (
        runtime_url.port != urlsplit(owner_url).port
        or runtime_url.path != urlsplit(owner_url).path
        or not runtime_url.password
    ):
        raise ValueError("Migration and runtime URLs must point to the same local database.")

    connection = await AsyncConnection.connect(owner_url, autocommit=True, connect_timeout=4)
    async with connection:
        row = await (
            await connection.execute(
                "SELECT to_regnamespace('frontdesk'), to_regclass('public.alembic_version')"
            )
        ).fetchone()
        if row is None or (row[0] is None and row[1] is not None):
            raise RuntimeError("Refusing to apply the voice baseline to the recruitment database.")
        if row[0] is None:
            await connection.execute(schema_path.read_text(encoding="utf-8-sig"), prepare=False)
        await connection.execute(
            schema_path.with_name("009_remove_better_auth.sql").read_text(encoding="utf-8"),
            prepare=False,
        )
        await connection.execute(
            schema_path.with_name("013_screening_retries.sql").read_text(encoding="utf-8"),
            prepare=False,
        )
        count = await (
            await connection.execute("""
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema = 'frontdesk' AND table_type = 'BASE TABLE'
        """)
        ).fetchone()
        extensions = await (
            await connection.execute("""
            SELECT extname FROM pg_extension WHERE extname IN ('vector', 'btree_gist')
        """)
        ).fetchall()
        guards = await (
            await connection.execute("""
            SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgname IN (
                'screening_snapshot_frozen', 'screening_items_snapshot_frozen',
                'call_attempts_require_consent'
            ) AND tgrelid IN (
                'frontdesk.screenings'::regclass, 'frontdesk.screening_items'::regclass,
                'frontdesk.call_attempts'::regclass
            )
        """)
        ).fetchone()
        slot_guard = await (
            await connection.execute("""
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'frontdesk.screening_bookings'::regclass AND contype = 'x'
        """)
        ).fetchone()
        if (
            count != (BASELINE_TABLE_COUNT,)
            or set(extensions) != {("vector",), ("btree_gist",)}
            or guards != (3,)
            or slot_guard is None
        ):
            raise RuntimeError("Local database does not match the locked voice baseline.")

        async with connection.transaction():
            await connection.execute(
                schema_path.with_name("002_voice_trace.sql").read_text(encoding="utf-8"),
                prepare=False,
            )
            role = await (
                await connection.execute("SELECT 1 FROM pg_roles WHERE rolname = 'frontdesk_voice'")
            ).fetchone()
            if role is None:
                await connection.execute(
                    sql.SQL("CREATE ROLE frontdesk_voice LOGIN PASSWORD {}").format(
                        sql.Literal(unquote(runtime_url.password))
                    )
                )
            await connection.execute(
                schema_path.with_name("008_ats_interview_readiness.sql").read_text(
                    encoding="utf-8"
                ),
                prepare=False,
            )
            await connection.execute(
                """
                INSERT INTO frontdesk.tenants (slug, name) VALUES (%s, %s)
                ON CONFLICT (slug) DO NOTHING
                """,
                (FIXTURE_TENANT_SLUG, "Frontdesk Voice Development"),
            )
            await connection.execute(
                schema_path.with_name("006_voice_access.sql").read_text(encoding="utf-8"),
                prepare=False,
            )
            await connection.execute(
                schema_path.with_name("016_dial_outcomes.sql").read_text(encoding="utf-8"),
                prepare=False,
            )
            await connection.execute(
                schema_path.with_name("017_voice_privacy.sql").read_text(encoding="utf-8"),
                prepare=False,
            )
    if not await Database(settings.secret_database_url()).ready():
        raise RuntimeError("The voice runtime could not read the initialized schema.")
