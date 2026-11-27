from typing import Any
from uuid import UUID

from sqlalchemy import JSON, ForeignKey, ForeignKeyConstraint, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from recruitment.adapters.db.models import Base, Owned


class AutomationRule(Owned, Base):
    __tablename__ = "automation_rules"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "opening_id"],
            ["job_openings.tenant_id", "job_openings.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "pool_id"], ["talent_pools.tenant_id", "talent_pools.id"]
        ),
    )
    name: Mapped[str]
    opening_id: Mapped[UUID]
    minimum_score: Mapped[int]
    action: Mapped[str]
    pool_id: Mapped[UUID | None]
    enabled: Mapped[bool] = mapped_column(default=False)
    revision: Mapped[int] = mapped_column(default=1)


class AutomationRun(Owned, Base):
    __tablename__ = "automation_runs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "rule_id", "ranking_id"),
        ForeignKeyConstraint(
            ["tenant_id", "rule_id"],
            ["automation_rules.tenant_id", "automation_rules.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "ranking_id"],
            ["section_rankings.tenant_id", "section_rankings.id"],
            ondelete="CASCADE",
        ),
    )
    rule_id: Mapped[UUID]
    ranking_id: Mapped[UUID]
    application_id: Mapped[UUID]
    rule_snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    outcome: Mapped[str]
    reason: Mapped[str]


class CompanyAlert(Owned, Base):
    __tablename__ = "company_alerts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "application_id"],
            ["applications.tenant_id", "applications.id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[UUID]
    title: Mapped[str]
    body: Mapped[str]


class AlertRead(Owned, Base):
    __tablename__ = "company_alert_reads"
    __table_args__ = (
        UniqueConstraint("tenant_id", "alert_id", "user_id"),
        ForeignKeyConstraint(
            ["tenant_id", "alert_id"],
            ["company_alerts.tenant_id", "company_alerts.id"],
            ondelete="CASCADE",
        ),
    )
    alert_id: Mapped[UUID]
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
