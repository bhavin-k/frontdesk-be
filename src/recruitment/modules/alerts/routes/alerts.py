from typing import Any
from uuid import UUID

from fastapi import APIRouter, Response

from recruitment.common.api.services import Services
from recruitment.modules.alerts.services.alerts import AlertService
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.company.routes.workspace import Limit, Offset

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Company alerts"])


@router.get("/alerts")
def alerts(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    return AlertService(services.tenants).alerts(actor, tenant_id, limit, offset)


@router.post("/alerts/{alert_id}/read", status_code=204)
def read(tenant_id: UUID, alert_id: UUID, actor: Actor, services: Services) -> Response:
    AlertService(services.tenants).mark_read(actor, tenant_id, alert_id)
    return Response(status_code=204)
