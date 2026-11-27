from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.adapters.db.models import Base, Owned


class OutgoingNotification(Owned, Base):
    __tablename__ = "outgoing_notifications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID | None]
    recipient: Mapped[str]
    subject: Mapped[str]
    body: Mapped[str]
    state: Mapped[str] = mapped_column(default="queued")
    error_code: Mapped[str | None]
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthoringUsage(Owned, Base):
    __tablename__ = "authoring_usage"
    actor_id: Mapped[UUID]
    kind: Mapped[str]
    model: Mapped[str]
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class EmailTemplate(Owned, Base):
    __tablename__ = "company_email_templates"
    name: Mapped[str]
    subject: Mapped[str]
    body: Mapped[str]
    revision: Mapped[int] = mapped_column(default=1)
    archived: Mapped[bool] = mapped_column(default=False)


class ContactPreference(Owned, Base):
    __tablename__ = "candidate_contact_preferences"
    __table_args__ = (
        UniqueConstraint("tenant_id", "candidate_id"),
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
            ondelete="CASCADE",
        ),
    )
    candidate_id: Mapped[UUID]
    email_blocked: Mapped[bool]
    reason: Mapped[str]
    revision: Mapped[int] = mapped_column(default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
