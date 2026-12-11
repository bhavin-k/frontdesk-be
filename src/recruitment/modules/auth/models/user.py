from datetime import datetime

from sqlalchemy import (
    DateTime,
    Index,
    String,
    Text,
    column,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Record
from recruitment.core.time import utcnow


class User(Record, Base):
    __tablename__ = "users"
    __table_args__ = (Index("users_email_normalized", func.lower(column("email")), unique=True),)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    # Better Auth credentials live in better_auth_accounts; API-only accounts keep this hash.
    password_hash: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text, default="", server_default="")
    email_verified: Mapped[bool] = mapped_column(default=False, server_default="false")
    image: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
