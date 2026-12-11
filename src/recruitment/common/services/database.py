"""Access the locked Frontdesk namespace without changing legacy SQLAlchemy bindings."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from pydantic import SecretStr

from recruitment.common.models.database import Connection
from recruitment.core.config import is_local_postgres_host
from recruitment.core.errors import AppError

RECRUITMENT_ROLE = "frontdesk_recruitment"


class SharedDatabase:
    def __init__(self, url: SecretStr | None, *, local_docker: bool = False) -> None:
        self.url = url
        self.local_docker = local_docker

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
            with psycopg.connect(
                dsn,
                row_factory=dict_row,
                connect_timeout=5,
                options="-c search_path=frontdesk,public -c timezone=UTC",
            ) as connection:
                yield connection
        except psycopg.IntegrityError:
            raise AppError("PHASE2_CONFLICT", "The shared records conflict.", 409) from None
        except psycopg.OperationalError:
            raise AppError(
                "PHASE2_DATABASE_UNAVAILABLE", "The local database is unavailable.", 503
            ) from None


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
