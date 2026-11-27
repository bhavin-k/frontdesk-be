from typing import Any
from uuid import UUID

from sqlalchemy import JSON, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.adapters.db.models import Base, Owned


class RankingRubric(Owned, Base):
    __tablename__ = "ranking_rubrics"
    __table_args__ = (
        UniqueConstraint("tenant_id", "opening_id", "version"),
        ForeignKeyConstraint(
            ["tenant_id", "opening_id"],
            ["job_openings.tenant_id", "job_openings.id"],
            ondelete="CASCADE",
        ),
    )
    opening_id: Mapped[UUID]
    version: Mapped[int]
    weights: Mapped[dict[str, int]] = mapped_column(JSON)


class SectionRanking(Owned, Base):
    __tablename__ = "section_rankings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    input_hash: Mapped[str]
    state: Mapped[str] = mapped_column(default="queued")
    failure_code: Mapped[str | None]
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
