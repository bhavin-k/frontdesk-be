from uuid import UUID

from sqlalchemy import (
    ForeignKey,
    ForeignKeyConstraint,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class ReviewDecision(Owned, Base):
    __tablename__ = "review_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "application_id", "evaluation_id"],
            [
                "matching_evaluations.tenant_id",
                "matching_evaluations.application_id",
                "matching_evaluations.id",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "evaluation_id", "role_assessment_id"],
            ["role_assessments.tenant_id", "role_assessments.evaluation_id", "role_assessments.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "application_id", "match_id"],
            ["match_runs.tenant_id", "match_runs.application_id", "match_runs.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    match_id: Mapped[UUID | None]
    evaluation_id: Mapped[UUID | None]
    role_assessment_id: Mapped[UUID | None]
    recruiter_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str]
    reason: Mapped[str | None] = mapped_column(Text)
