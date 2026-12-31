"""Access the shared Frontdesk schema for recruitment and screening."""

import logging
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.parse import urlsplit
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import SecretStr

from recruitment.common.models.database import Connection
from recruitment.core.config import is_local_postgres_host
from recruitment.core.errors import AppError
from recruitment.core.logging import database_error

logger = logging.getLogger(__name__)
RECRUITMENT_ROLE = "frontdesk_recruitment"
CONNECT_TIMEOUT_SECONDS = 5
# Ends a stuck query so its job fails and retries instead of holding a worker forever.
STATEMENT_TIMEOUT_MS = 60_000
CONNECTION_OPTIONS = (
    f"-c search_path=frontdesk,public -c timezone=UTC -c statement_timeout={STATEMENT_TIMEOUT_MS}"
)


class SharedDatabase:
    """Open a connection per transaction, or borrow one from a pool when given a size."""

    def __init__(
        self, url: SecretStr | None, *, local_docker: bool = False, pool_size: int | None = None
    ) -> None:
        self.url = url
        self.local_docker = local_docker
        self.pool_size = pool_size
        self.pool: ConnectionPool[Connection] | None = None
        self.pool_lock = Lock()

    @property
    def enabled(self) -> bool:
        return self.url is not None

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        if self.url is None:
            raise AppError("PHASE2_DISABLED", "Bulk intake is unavailable.", 503)
        try:
            dsn = self.url.get_secret_value()
            address = urlsplit(dsn)
            if (
                address.scheme not in {"postgresql", "postgres"}
                or not is_local_postgres_host(address.hostname, local_docker=self.local_docker)
                or address.username != RECRUITMENT_ROLE
                or address.query
                or address.fragment
            ):
                raise AppError("PHASE2_DATABASE_CONFIG", "Check the local database settings.", 503)
            with self.connect(dsn) as connection:
                yield connection
        except psycopg.IntegrityError as error:
            # No traceback: the constraint detail quotes the conflicting values.
            logger.warning("phase2.database_conflict %s", database_error(error))
            raise AppError("PHASE2_CONFLICT", "The shared records conflict.", 409) from None
        except psycopg.OperationalError as error:
            logger.error("phase2.database_unavailable %s", database_error(error), exc_info=True)
            raise AppError(
                "PHASE2_DATABASE_UNAVAILABLE", "The local database is unavailable.", 503
            ) from None

    def connect(self, dsn: str) -> AbstractContextManager[Connection]:
        if self.pool_size is None:
            return psycopg.connect(
                dsn,
                row_factory=dict_row,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                options=CONNECTION_OPTIONS,
            )
        with self.pool_lock:
            if self.pool is None:
                self.pool = ConnectionPool(
                    dsn,
                    kwargs={
                        "row_factory": dict_row,
                        "connect_timeout": CONNECT_TIMEOUT_SECONDS,
                        "options": CONNECTION_OPTIONS,
                    },
                    min_size=1,
                    max_size=self.pool_size,
                    check=ConnectionPool.check_connection,
                    open=True,
                )
        return self.pool.connection()

    def close(self) -> None:
        if self.pool is not None:
            self.pool.close()


def lock(connection: Connection, key: str) -> None:
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


class LocalAssets:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def path(self, tenant: UUID, file: UUID) -> Path:
        target = (self.root / str(tenant) / str(file)).resolve()
        if not target.is_relative_to(self.root):
            raise AppError("ASSET_STORAGE", "The document could not be stored.", 503)
        return target

    def write(self, tenant: UUID, file: UUID, content: bytes) -> None:
        target = self.path(tenant, file)
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
            staged = Path(temporary.name)
            try:
                temporary.write(content)
                temporary.close()
                staged.replace(target)
            finally:
                temporary.close()
                staged.unlink(missing_ok=True)

    def read(self, tenant: UUID, file: UUID) -> bytes:
        return self.path(tenant, file).read_bytes()
