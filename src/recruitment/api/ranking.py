from typing import Any
from uuid import UUID

from fastapi import APIRouter

from recruitment.api.dependencies import Actor, Services
from recruitment.api.recruitment import RequestKey
from recruitment.api.workspace import Limit, Offset
from recruitment.domain.ranking import RubricUpdate
from recruitment.services.ranking import RankingService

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
