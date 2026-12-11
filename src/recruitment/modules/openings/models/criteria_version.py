from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    ForeignKeyConstraint,
    Numeric,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class CriteriaVersion(Owned, Base):
    __tablename__ = "job_criteria_versions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("opening_id", "version"),
        UniqueConstraint("opening_id", "source_revision"),
        ForeignKeyConstraint(
            ["tenant_id", "opening_id"],
            ["job_openings.tenant_id", "job_openings.id"],
            ondelete="CASCADE",
        ),
    )
    opening_id: Mapped[UUID]
    version: Mapped[int] = mapped_column(default=1)
    shortlist_threshold: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    source_revision: Mapped[int] = mapped_column(default=1)
    processing_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
