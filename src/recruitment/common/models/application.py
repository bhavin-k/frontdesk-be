from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned
from recruitment.core.time import utcnow


class Application(Owned, Base):
    __tablename__ = "applications"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "id", "current_resume_id"],
            ["resumes.tenant_id", "resumes.application_id", "resumes.id"],
            name="fk_current_resume",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "opening_id"],
            ["job_openings.tenant_id", "job_openings.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "id", "latest_match_id"],
            ["match_runs.tenant_id", "match_runs.application_id", "match_runs.id"],
            name="fk_latest_match",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        Index(
            "uq_active_application",
            "tenant_id",
            "candidate_id",
            "opening_id",
            unique=True,
            postgresql_where=text("rejected_at IS NULL"),
        ),
        Index("ix_application_expiry", "tenant_id", "retention_expires_at"),
        ForeignKeyConstraint(
            ["tenant_id", "id", "latest_evaluation_id"],
            [
                "matching_evaluations.tenant_id",
                "matching_evaluations.application_id",
                "matching_evaluations.id",
            ],
            name="fk_latest_evaluation",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
    )
    candidate_id: Mapped[UUID]
    opening_id: Mapped[UUID]
    status: Mapped[str] = mapped_column(default="processing")
    latest_match_id: Mapped[UUID | None]
    latest_evaluation_id: Mapped[UUID | None]
    current_resume_id: Mapped[UUID | None]
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retention_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lock_version: Mapped[int] = mapped_column(default=1)
