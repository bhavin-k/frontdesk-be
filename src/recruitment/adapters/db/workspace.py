"""Company hiring workspace persistence. Each table has forced tenant RLS."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, DateTime, ForeignKey, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.adapters.db.models import Base, Owned
from recruitment.core.time import utcnow


class ApplicationProgress(Owned, Base):
    __tablename__ = "application_progress"
    __table_args__ = (
        UniqueConstraint("tenant_id", "application_id"),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    stage: Mapped[str]
    revision: Mapped[int] = mapped_column(default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class StageEvent(Owned, Base):
    __tablename__ = "application_stage_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    previous_stage: Mapped[str]
    stage: Mapped[str]
    reason: Mapped[str]


class CandidateNote(Owned, Base):
    __tablename__ = "candidate_notes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
            ondelete="CASCADE",
        ),
    )
    candidate_id: Mapped[UUID]
    author_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str]


class CandidateTags(Owned, Base):
    __tablename__ = "candidate_tags"
    __table_args__ = (
        UniqueConstraint("tenant_id", "candidate_id"),
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
            ondelete="CASCADE",
        ),
    )
    candidate_id: Mapped[UUID]
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    revision: Mapped[int] = mapped_column(default=1)


class TalentPool(Owned, Base):
    __tablename__ = "talent_pools"
    __table_args__ = (UniqueConstraint("tenant_id", "id"), UniqueConstraint("tenant_id", "name"))
    name: Mapped[str]
    description: Mapped[str] = mapped_column(default="")
    archived: Mapped[bool] = mapped_column(default=False)
    revision: Mapped[int] = mapped_column(default=1)


class PoolMember(Owned, Base):
    __tablename__ = "talent_pool_members"
    __table_args__ = (
        UniqueConstraint("tenant_id", "pool_id", "candidate_id"),
        ForeignKeyConstraint(
            ["tenant_id", "pool_id"],
            ["talent_pools.tenant_id", "talent_pools.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
            ondelete="CASCADE",
        ),
    )
    pool_id: Mapped[UUID]
    candidate_id: Mapped[UUID]


class DictionaryEntry(Owned, Base):
    __tablename__ = "company_dictionary"
    __table_args__ = (UniqueConstraint("tenant_id", "category", "label"),)
    category: Mapped[str]
    label: Mapped[str]
    archived: Mapped[bool] = mapped_column(default=False)


class WorkspaceAudit(Owned, Base):
    __tablename__ = "workspace_audit"
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str]
    subject_id: Mapped[UUID]
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
