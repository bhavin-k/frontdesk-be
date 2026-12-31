from sqlalchemy import (
    Index,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Record


class LoginAttempt(Record, Base):
    __tablename__ = "login_attempts"
    __table_args__ = (Index("ix_login_attempts_identity", "identity_hash", "created_at"),)
    identity_hash: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(default="login", server_default="login")
    client_hash: Mapped[str | None] = mapped_column(String(64))
