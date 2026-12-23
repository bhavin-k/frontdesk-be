from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Record


class Tenant(Record, Base):
    __tablename__ = "tenants"
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str]
    timezone: Mapped[str] = mapped_column(default="Asia/Kolkata")
    status: Mapped[str] = mapped_column(server_default="active")
    rejected_retention_days: Mapped[int] = mapped_column(server_default="7")
    candidate_retention_days: Mapped[int] = mapped_column(server_default="30")
