from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    ForeignKeyConstraint,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class CriterionResult(Owned, Base):
    __tablename__ = "criterion_results"
    __table_args__ = (
        UniqueConstraint("match_id", "criterion_id"),
        ForeignKeyConstraint(
            ["tenant_id", "match_id"],
            ["match_runs.tenant_id", "match_runs.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "criterion_id"],
            ["job_criteria.tenant_id", "job_criteria.id"],
        ),
    )
    match_id: Mapped[UUID]
    criterion_id: Mapped[UUID]
    status: Mapped[str]
    confidence: Mapped[Decimal] = mapped_column(Numeric(5, 4))
    reason: Mapped[str] = mapped_column(Text)
