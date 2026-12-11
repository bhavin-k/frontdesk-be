from uuid import UUID

from sqlalchemy import (
    ForeignKeyConstraint,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped

from recruitment.common.models.base import Base, Owned


class Resume(Owned, Base):
    __tablename__ = "resumes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "application_id", "id"),
        UniqueConstraint("upload_id"),
        UniqueConstraint("application_id", "version"),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "upload_id"],
            ["cv_uploads.tenant_id", "cv_uploads.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    upload_id: Mapped[UUID]
    version: Mapped[int]
