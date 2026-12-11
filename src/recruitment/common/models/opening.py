from typing import Any

from sqlalchemy import (
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class Opening(Owned, Base):
    __tablename__ = "job_openings"
    __table_args__ = (UniqueConstraint("tenant_id", "id"),)
    title: Mapped[str] = mapped_column(String(200))
    job_description: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(default="active")
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    questions: Mapped[list[str]] = mapped_column(JSON, default=list)
    revision: Mapped[int] = mapped_column(default=1)
    source_revision: Mapped[int] = mapped_column(default=1)
