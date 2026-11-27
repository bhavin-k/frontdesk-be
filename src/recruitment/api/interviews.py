from typing import Any
from uuid import UUID

from fastapi import APIRouter

from recruitment.api.dependencies import Actor, Services
from recruitment.api.recruitment import RequestKey
from recruitment.api.workspace import Limit, Offset
from recruitment.domain.interviews import (
    InterviewAction,
    InterviewCreate,
    InterviewPreferences,
    ScorecardCreate,
)
from recruitment.services.interviews import InterviewService

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Interviews"])


@router.get("/interviews")
def interviews(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    return InterviewService(services.tenants).list(actor, tenant_id, limit, offset)


@router.post("/interviews", status_code=201)
def create(
    tenant_id: UUID, payload: InterviewCreate, key: RequestKey, actor: Actor, services: Services
) -> dict[str, Any]:
    return InterviewService(services.tenants).create(actor, tenant_id, payload, key)


@router.post("/interviews/{interview_id}/actions")
def action(
    tenant_id: UUID,
    interview_id: UUID,
    payload: InterviewAction,
    key: RequestKey,
    actor: Actor,
    services: Services,
) -> dict[str, Any]:
    return InterviewService(services.tenants).action(actor, tenant_id, interview_id, payload, key)


@router.get("/interviews/{interview_id}/scorecards")
def scorecards(
    tenant_id: UUID, interview_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return InterviewService(services.tenants).scorecards(actor, tenant_id, interview_id)


@router.post("/interviews/{interview_id}/scorecards", status_code=201)
def score(
    tenant_id: UUID,
    interview_id: UUID,
    payload: ScorecardCreate,
    key: RequestKey,
    actor: Actor,
    services: Services,
) -> dict[str, Any]:
    return InterviewService(services.tenants).scorecards(
        actor, tenant_id, interview_id, payload, key
    )


@router.get("/agent-settings")
def preferences(tenant_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return InterviewService(services.tenants).preferences(actor, tenant_id)


@router.patch("/agent-settings")
def save_preferences(
    tenant_id: UUID, payload: InterviewPreferences, actor: Actor, services: Services
) -> dict[str, Any]:
    return InterviewService(services.tenants).preferences(actor, tenant_id, payload)
