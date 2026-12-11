from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned
from recruitment.core.time import utcnow


class CVUpload(Owned, Base):
    __tablename__ = "cv_uploads"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("file_id", "opening_id"),
        Index("ix_upload_review", "tenant_id", "status", "created_at"),
        ForeignKeyConstraint(
            ["tenant_id", "resolved_candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "file_id"],
            ["resume_files.tenant_id", "resume_files.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "opening_id"],
            ["job_openings.tenant_id", "job_openings.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    file_id: Mapped[UUID]
    opening_id: Mapped[UUID | None]
    matching_openings: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, server_default="[]"
    )
    application_id: Mapped[UUID | None]
    status: Mapped[str] = mapped_column(default="queued")
    review_reason: Mapped[str | None]
    source_received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_candidate_id: Mapped[UUID | None]
    identity_choice: Mapped[str | None]
    retention_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
