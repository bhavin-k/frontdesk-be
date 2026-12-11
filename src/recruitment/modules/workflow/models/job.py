from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DateTime,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned
from recruitment.core.time import utcnow


class Job(Owned, Base):
    __tablename__ = "job_runs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        Index(
            "ix_job_claim",
            "available_at",
            "lease_expires_at",
            postgresql_where=text("state IN ('queued','retry_wait','running')"),
        ),
    )
    kind: Mapped[str]
    aggregate_id: Mapped[UUID]
    dedupe_key: Mapped[str] = mapped_column(unique=True)
    state: Mapped[str] = mapped_column(default="queued")
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_token: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[str | None]
