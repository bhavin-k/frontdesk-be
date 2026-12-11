from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class JobPublication(Owned, Base):
    __tablename__ = "job_publications"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "opening_id"),
        ForeignKeyConstraint(
            ["tenant_id", "opening_id"],
            ["job_openings.tenant_id", "job_openings.id"],
            ondelete="CASCADE",
        ),
    )
    opening_id: Mapped[UUID]
    enabled: Mapped[bool] = mapped_column(default=False)
    revision: Mapped[int] = mapped_column(default=1)
    consent_text: Mapped[str]
    questions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)


class PublicSubmission(Owned, Base):
    __tablename__ = "public_applications"
    __table_args__ = (
        UniqueConstraint("tenant_id", "publication_id", "request_hash"),
        ForeignKeyConstraint(
            ["tenant_id", "publication_id"],
            ["job_publications.tenant_id", "job_publications.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "upload_id"],
            ["cv_uploads.tenant_id", "cv_uploads.id"],
            ondelete="CASCADE",
        ),
    )
    publication_id: Mapped[UUID]
    upload_id: Mapped[UUID]
    request_hash: Mapped[str]
    fingerprint: Mapped[str]
    name: Mapped[str]
    email: Mapped[str]
    form_revision: Mapped[int]
    questions: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    answers: Mapped[dict[str, Any]] = mapped_column(JSON)
    grading: Mapped[dict[str, Any]] = mapped_column(JSON)
    consent_text: Mapped[str]
    consent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
