from sqlalchemy import (
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.common.models.base import Base, Owned


class RetentionSetting(Owned, Base):
    __tablename__ = "tenant_retention_settings"
    __table_args__ = (UniqueConstraint("tenant_id"),)
    rejected_retention_days: Mapped[int] = mapped_column(default=7)
    other_candidate_retention_days: Mapped[int] = mapped_column(default=30)
