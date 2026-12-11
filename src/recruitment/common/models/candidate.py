from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class Candidate(Owned, Base):
    __tablename__ = "candidates"
    __table_args__ = (UniqueConstraint("tenant_id", "id"),)
    profile: Mapped[dict[str, Any]] = mapped_column(JSON)
    current_source_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_source_key: Mapped[str | None]
    contact_revision: Mapped[int] = mapped_column(default=1, server_default="1")
    contact_overrides: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, server_default="{}"
    )
