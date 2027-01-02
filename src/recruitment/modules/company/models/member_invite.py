from datetime import datetime

from sqlalchemy import DateTime
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class MemberInvite(Owned, Base):
    __tablename__ = "member_invites"
    email: Mapped[str]
    role: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending")
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
