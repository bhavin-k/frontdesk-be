from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from recruitment.common.models.application import Application
from recruitment.common.models.candidate import Candidate
from recruitment.common.services.persistence import missing
from recruitment.modules.alerts.models.automation import AlertRead, CompanyAlert
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService


class AlertService:
    def __init__(self, tenants: TenancyService) -> None:
        self.tenants = tenants

    def alerts(self, actor: Principal, tenant: UUID, limit: int, offset: int) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            rows = s.execute(
                select(CompanyAlert, Candidate.id, AlertRead.id)
                .join(Application, Application.id == CompanyAlert.application_id)
                .join(Candidate, Candidate.id == Application.candidate_id)
                .outerjoin(
                    AlertRead,
                    (AlertRead.alert_id == CompanyAlert.id) & (AlertRead.user_id == actor.user_id),
                )
                .order_by(CompanyAlert.created_at.desc(), CompanyAlert.id)
                .limit(limit)
                .offset(offset)
            )
            return {
                "items": [
                    {
                        "id": row.id,
                        "title": row.title,
                        "body": row.body,
                        "candidate_id": candidate,
                        "read": receipt is not None,
                        "created_at": row.created_at,
                    }
                    for row, candidate, receipt in rows
                ],
                "limit": limit,
                "offset": offset,
            }

    def mark_read(self, actor: Principal, tenant: UUID, id: UUID) -> None:
        with self.tenants.scope(actor, tenant) as s:
            if not s.get(CompanyAlert, id):
                raise missing()
            s.execute(
                insert(AlertRead)
                .values(id=uuid4(), tenant_id=tenant, alert_id=id, user_id=actor.user_id)
                .on_conflict_do_nothing(index_elements=["tenant_id", "alert_id", "user_id"])
            )
