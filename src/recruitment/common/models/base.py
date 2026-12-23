from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    DateTime,
    ForeignKey,
    MetaData,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from recruitment.core.time import utcnow


class Base(DeclarativeBase):
    metadata = MetaData(schema="frontdesk")
    type_annotation_map = {str: Text()}


class Record:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Owned(Record):
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
