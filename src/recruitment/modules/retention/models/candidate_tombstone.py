from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DateTime,
    ForeignKey,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base
from recruitment.core.time import utcnow


class Tombstone(Base):
    __tablename__ = "candidate_data_tombstones"
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    application_id: Mapped[UUID] = mapped_column(primary_key=True)
    role_id: Mapped[UUID]
    final_status: Mapped[str]
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
