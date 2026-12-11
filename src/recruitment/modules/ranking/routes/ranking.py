from typing import Any
from uuid import UUID

from fastapi import APIRouter

from recruitment.common.api.services import Services
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.company.routes.workspace import Limit, Offset
from recruitment.modules.intake.routes.recruitment import RequestKey
from recruitment.modules.ranking.models.ranking_rules import RubricUpdate
from recruitment.modules.ranking.services.ranking import RankingService

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Section ranking"])


@router.get("/openings/{opening_id}/ranking-rubric")
def rubric(tenant_id: UUID, opening_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return RankingService(services.tenants, services.recruitment.settings).rubric(
        actor, tenant_id, opening_id
    )


@router.post("/openings/{opening_id}/ranking-rubric", status_code=201)
def save_rubric(
    tenant_id: UUID, opening_id: UUID, payload: RubricUpdate, actor: Actor, services: Services
) -> dict[str, Any]:
    return RankingService(services.tenants, services.recruitment.settings).rubric(
        actor, tenant_id, opening_id, payload
    )


@router.get("/applications/{application_id}/rankings")
def runs(
    tenant_id: UUID,
    application_id: UUID,
    actor: Actor,
    services: Services,
    limit: Limit = 20,
    offset: Offset = 0,
) -> dict[str, Any]:
    return RankingService(services.tenants, services.recruitment.settings).runs(
        actor, tenant_id, application_id, limit, offset
    )


@router.post("/applications/{application_id}/rankings", status_code=202)
def request(
    tenant_id: UUID, application_id: UUID, key: RequestKey, actor: Actor, services: Services
) -> dict[str, Any]:
    return RankingService(services.tenants, services.recruitment.settings).request(
        actor, tenant_id, application_id, key
    )
