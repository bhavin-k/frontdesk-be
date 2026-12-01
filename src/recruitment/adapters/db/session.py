from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

from recruitment.core.config import Settings
from recruitment.core.request_metrics import instrument


class Database:
    def __init__(self, settings: Settings) -> None:
        def build(url: SecretStr, role: str, pre_ping: bool) -> Engine:
            return self._engine(
                url.get_secret_value(),
                role,
                pre_ping=pre_ping,
                recycle=settings.db_pool_recycle_seconds,
                size=settings.db_pool_size,
                overflow=settings.db_max_overflow,
            )

        request_ping = settings.db_request_pool_pre_ping
        self.api = build(settings.database_url, "recruitment_api", request_ping)
        self.auth = build(settings.auth_database_url, "recruitment_auth", request_ping)
        # Background processes can sit idle for long periods, so they keep the ping.
        self.worker = build(settings.worker_database_url, "recruitment_worker", True)
        self.dispatcher = build(settings.dispatcher_database_url, "recruitment_dispatcher", True)
        for engine in (self.api, self.auth):
            instrument(engine)

    @staticmethod
    def _engine(
        url: str, role: str, *, pre_ping: bool, recycle: int, size: int, overflow: int
    ) -> Engine:
        from sqlalchemy import event

        # A pre-ping costs one extra round trip on every checkout. Request engines rely on
        # pool_recycle plus TCP keepalives instead, so stale connections are replaced before
        # the server or a proxy drops them.
        engine = create_engine(
            url,
            pool_pre_ping=pre_ping,
            pool_recycle=recycle,
            pool_size=size,
            max_overflow=overflow,
            hide_parameters=True,
            connect_args={
                "connect_timeout": 10,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
            },
        )

        @event.listens_for(engine, "connect")
        def verify_role(connection: object, _: object) -> None:
            # DBAPI connection is deliberately checked before any application query.
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute(
                    "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles "
                    "WHERE rolname = current_user"
                )
                actual, superuser, bypass = cursor.fetchone()
                if actual != role or superuser or bypass:
                    raise RuntimeError(f"Database connection must use the restricted {role} role.")
            connection.rollback()  # type: ignore[attr-defined]

        return engine

    @contextmanager
    def transaction(
        self, engine: Engine, tenant_id: UUID | None = None, user_id: UUID | None = None
    ) -> Iterator[Session]:
        with Session(engine) as session, session.begin():
            session.execute(
                text(
                    "SELECT set_config('TimeZone', 'UTC', true), "
                    "set_config('app.tenant_id', :tenant, true), "
                    "set_config('app.user_id', :user, true)"
                ),
                {
                    "tenant": str(tenant_id) if tenant_id else "",
                    "user": str(user_id) if user_id else "",
                },
            )
            yield session

    def dispose(self) -> None:
        for engine in (self.api, self.auth, self.worker, self.dispatcher):
            engine.dispose()

    def warm(self) -> None:
        def check(engine: Engine) -> None:
            with self.transaction(engine) as session:
                session.execute(text("SELECT 1"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(check, (self.api, self.auth)))
