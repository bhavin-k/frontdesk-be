from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    ForeignKeyConstraint,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class JobCriterion(Owned, Base):
    __tablename__ = "job_criteria"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("version_id", "position"),
        ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["job_criteria_versions.tenant_id", "job_criteria_versions.id"],
            ondelete="CASCADE",
        ),
    )
    version_id: Mapped[UUID]
    position: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    required: Mapped[bool]
    strict: Mapped[bool]
    weight: Mapped[Decimal] = mapped_column(Numeric(8, 3))
    source_evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
