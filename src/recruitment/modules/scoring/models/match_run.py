from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKeyConstraint,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned
from recruitment.core.time import utcnow


class MatchRun(Owned, Base):
    __tablename__ = "match_runs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "application_id", "id"),
        UniqueConstraint(
            "resume_id", "criteria_version_id", "policy_version", name="uq_match_policy"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "application_id", "resume_id"],
            ["resumes.tenant_id", "resumes.application_id", "resumes.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "criteria_version_id"],
            ["job_criteria_versions.tenant_id", "job_criteria_versions.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    resume_id: Mapped[UUID]
    criteria_version_id: Mapped[UUID]
    recommendation: Mapped[str]
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    reason: Mapped[str] = mapped_column(Text)
    model: Mapped[str]
    provider: Mapped[str]
    prompt_version: Mapped[str]
    policy_version: Mapped[str] = mapped_column(default="legacy-v1", server_default="legacy-v1")
    missing_required_criteria: Mapped[list[str]] = mapped_column(JSON)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
