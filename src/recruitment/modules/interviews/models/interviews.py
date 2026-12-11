from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, DateTime, ForeignKey, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class CompanyInterview(Owned, Base):
    __tablename__ = "company_interviews"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    interviewer_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    mode: Mapped[str]
    location: Mapped[str]
    questions: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(default="scheduled")
    revision: Mapped[int] = mapped_column(default=1)


class InterviewScorecard(Owned, Base):
    __tablename__ = "interview_scorecards"
    __table_args__ = (
        UniqueConstraint("tenant_id", "interview_id", "author_id"),
        ForeignKeyConstraint(
            ["tenant_id", "interview_id"],
            ["company_interviews.tenant_id", "company_interviews.id"],
            ondelete="CASCADE",
        ),
    )
    interview_id: Mapped[UUID]
    author_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    criteria: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    recommendation: Mapped[str]
    summary: Mapped[str]


class AgentPreferences(Owned, Base):
    __tablename__ = "agent_preferences"
    __table_args__ = (UniqueConstraint("tenant_id"),)
    preferences: Mapped[dict[str, Any]] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(default=1)
