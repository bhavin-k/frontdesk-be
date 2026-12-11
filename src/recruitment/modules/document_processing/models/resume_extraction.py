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


class ResumeExtraction(Owned, Base):
    __tablename__ = "resume_extractions"
    __table_args__ = (
        UniqueConstraint("upload_id"),
        ForeignKeyConstraint(
            ["tenant_id", "upload_id"],
            ["cv_uploads.tenant_id", "cv_uploads.id"],
            ondelete="CASCADE",
        ),
    )
    upload_id: Mapped[UUID]
    pages: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    method: Mapped[str]
    confidence: Mapped[Decimal] = mapped_column(Numeric(5, 4))
    profile: Mapped[dict[str, Any]] = mapped_column(JSON)
    profile_model: Mapped[str]
    prompt_version: Mapped[str]
