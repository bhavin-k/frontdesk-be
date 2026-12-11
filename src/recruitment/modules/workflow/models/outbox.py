from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DateTime,
    Index,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned
from recruitment.core.time import utcnow


class Outbox(Owned, Base):
    __tablename__ = "outbox_messages"
    __table_args__ = (
        Index("ix_outbox_pending", "available_at", postgresql_where=text("dispatched_at IS NULL")),
    )
    kind: Mapped[str]
    aggregate_id: Mapped[UUID]
    dedupe_key: Mapped[str] = mapped_column(unique=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
