from uuid import UUID

from sqlalchemy import (
    ForeignKeyConstraint,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped

from recruitment.common.models.base import Base, Owned


class Contact(Owned, Base):
    __tablename__ = "candidate_contacts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "kind", "value"),
        UniqueConstraint("tenant_id", "candidate_id", "kind"),
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
            ondelete="CASCADE",
        ),
    )
    candidate_id: Mapped[UUID]
    kind: Mapped[str]
    value: Mapped[str]
