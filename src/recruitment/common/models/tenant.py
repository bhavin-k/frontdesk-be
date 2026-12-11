from sqlalchemy import (
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Record


class Tenant(Record, Base):
    __tablename__ = "tenants"
    name: Mapped[str] = mapped_column(String(200))
    timezone: Mapped[str] = mapped_column(default="Asia/Kolkata")
