from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import Field

from recruitment.common.api.services import Services
from recruitment.common.models.contracts import StrictModel
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.candidates.services.candidate_detail import CandidateDetailService
from recruitment.modules.company.models.workspace_rules import (
    ApplicationCreate,
    DictionaryItem,
    NoteCreate,
    PoolCreate,
    PoolMemberCreate,
    PoolUpdate,
    StageChange,
    TagsUpdate,
)
from recruitment.modules.company.services.workspace import WorkspaceService, audit
from recruitment.modules.intake.routes.recruitment import RequestKey
from recruitment.modules.openings.services.job_candidates import JobCandidateService
from recruitment.modules.openings.services.openings import OpeningService

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Company hiring"])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=10000)]


class JobPresentation(StrictModel):
    expected_revision: int = Field(ge=1)
    featured: bool


@router.patch("/openings/{opening_id}/presentation")
def presentation(
    tenant_id: UUID, opening_id: UUID, payload: JobPresentation, actor: Actor, services: Services
) -> dict[str, Any]:
    with services.tenants.scope(actor, tenant_id) as session:
        row = OpeningService.locked(session, opening_id, payload.expected_revision)
        row.details = {**row.details, "featured": payload.featured}
        row.revision += 1
        audit(
            session,
            actor,
            tenant_id,
            "opening.featured_changed",
            row.id,
            {"featured": payload.featured},
        )
        session.flush()
        return OpeningService.read_session(session, row.id)


@router.get("/openings/{opening_id}/candidates")
def job_candidates(
    tenant_id: UUID,
    opening_id: UUID,
    actor: Actor,
    services: Services,
    q: Annotated[str, Query(max_length=200)] = "",
    stage: Annotated[
        str,
        Query(pattern="^(|review|shortlisted|screening|interview|offer|hired|rejected|withdrawn)$"),
    ] = "",
    source: Annotated[str, Query(max_length=100)] = "",
    location: Annotated[str, Query(max_length=200)] = "",
    alerts: bool = False,
    min_score: Annotated[float | None, Query(ge=0, le=100)] = None,
    min_experience: Annotated[float | None, Query(ge=0, le=80)] = None,
    sort: Literal["name", "score", "applied", "status", "experience"] = "score",
    direction: Literal["asc", "desc"] = "desc",
    limit: Limit = 20,
    offset: Offset = 0,
) -> dict[str, Any]:
    return JobCandidateService(services.tenants).list(
        actor,
        tenant_id,
        opening_id,
        q=q,
        stage=stage,
        source=source,
        location=location,
        alerts=alerts,
        min_score=min_score,
        min_experience=min_experience,
        sort=sort,
        direction=direction,
        limit=limit,
        offset=offset,
    )


@router.get("/candidates/{candidate_id}/detail-context")
def detail_context(
    tenant_id: UUID,
    candidate_id: UUID,
    actor: Actor,
    services: Services,
    application_id: UUID | None = None,
) -> dict[str, Any]:
    return CandidateDetailService(services.tenants).read(
        actor, tenant_id, candidate_id, application_id
    )


@router.get("/pipeline")
def pipeline(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 100, offset: Offset = 0
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).applications(actor, tenant_id, None, limit, offset)


@router.get("/candidates/{candidate_id}/applications")
def applications(
    tenant_id: UUID,
    candidate_id: UUID,
    actor: Actor,
    services: Services,
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).applications(
        actor, tenant_id, candidate_id, limit, offset
    )


@router.post("/candidates/{candidate_id}/applications", status_code=202)
def apply(
    tenant_id: UUID,
    candidate_id: UUID,
    payload: ApplicationCreate,
    key: RequestKey,
    actor: Actor,
    services: Services,
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).add_application(
        actor, tenant_id, candidate_id, payload.opening_id, key
    )


@router.post("/applications/{application_id}/stage")
def stage(
    tenant_id: UUID,
    application_id: UUID,
    payload: StageChange,
    key: RequestKey,
    actor: Actor,
    services: Services,
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).change_stage(
        actor, tenant_id, application_id, payload, key
    )


@router.get("/candidates/{candidate_id}/activity")
def activity(
    tenant_id: UUID, candidate_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).activity(actor, tenant_id, candidate_id)


@router.post("/candidates/{candidate_id}/notes", status_code=201)
def note(
    tenant_id: UUID,
    candidate_id: UUID,
    payload: NoteCreate,
    key: RequestKey,
    actor: Actor,
    services: Services,
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).note(
        actor, tenant_id, candidate_id, payload.body, key
    )


@router.patch("/candidates/{candidate_id}/tags")
def tags(
    tenant_id: UUID, candidate_id: UUID, payload: TagsUpdate, actor: Actor, services: Services
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).tags(actor, tenant_id, candidate_id, payload)


@router.get("/talent-pools")
def pools(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 100, offset: Offset = 0
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).pools(actor, tenant_id, limit, offset)


@router.post("/talent-pools", status_code=201)
def create_pool(
    tenant_id: UUID, payload: PoolCreate, key: RequestKey, actor: Actor, services: Services
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).save_pool(actor, tenant_id, payload, key)


@router.patch("/talent-pools/{pool_id}")
def update_pool(
    tenant_id: UUID, pool_id: UUID, payload: PoolUpdate, actor: Actor, services: Services
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).save_pool(actor, tenant_id, payload, pool_id=pool_id)


@router.get("/talent-pools/{pool_id}/members")
def members(
    tenant_id: UUID,
    pool_id: UUID,
    actor: Actor,
    services: Services,
    limit: Limit = 100,
    offset: Offset = 0,
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).pool_members(actor, tenant_id, pool_id, limit, offset)


@router.post("/talent-pools/{pool_id}/members", status_code=204)
def add_member(
    tenant_id: UUID, pool_id: UUID, payload: PoolMemberCreate, actor: Actor, services: Services
) -> Response:
    WorkspaceService(services.tenants).pool_member(actor, tenant_id, pool_id, payload.candidate_id)
    return Response(status_code=204)


@router.delete("/talent-pools/{pool_id}/members/{candidate_id}", status_code=204)
def remove_member(
    tenant_id: UUID, pool_id: UUID, candidate_id: UUID, actor: Actor, services: Services
) -> Response:
    WorkspaceService(services.tenants).pool_member(
        actor, tenant_id, pool_id, candidate_id, remove=True
    )
    return Response(status_code=204)


@router.get("/dictionaries")
def dictionaries(tenant_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return WorkspaceService(services.tenants).dictionaries(actor, tenant_id)


@router.post("/dictionaries", status_code=201)
def dictionary_add(
    tenant_id: UUID, payload: DictionaryItem, actor: Actor, services: Services
) -> dict[str, Any]:
    return WorkspaceService(services.tenants).dictionary_add(
        actor, tenant_id, payload.category, payload.label
    )


@router.delete("/dictionaries/{item_id}", status_code=204)
def dictionary_archive(
    tenant_id: UUID, item_id: UUID, actor: Actor, services: Services
) -> Response:
    WorkspaceService(services.tenants).dictionary_archive(actor, tenant_id, item_id)
    return Response(status_code=204)
