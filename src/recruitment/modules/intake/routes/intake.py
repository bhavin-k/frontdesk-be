from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, Response

from recruitment.common.api.services import Services
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.intake.routes.recruitment import RequestKey
from recruitment.modules.intake.schemas.intake_schemas import (
    CandidateList,
    CandidateRead,
    ContactPatch,
    IdentityList,
    IdentityRead,
    IdentityResolve,
    ResumeVersionList,
)

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["CV intake"])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=10000)]


@router.get("/candidates", response_model=CandidateList)
def candidates(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    return services.candidates.list(actor, tenant_id, limit, offset)


@router.get("/candidates/{candidate_id}", response_model=CandidateRead)
def candidate(
    tenant_id: UUID, candidate_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.candidates.get(actor, tenant_id, candidate_id)


@router.patch("/candidates/{candidate_id}", response_model=CandidateRead)
def correct(
    tenant_id: UUID, candidate_id: UUID, payload: ContactPatch, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.candidates.patch(
        actor, tenant_id, candidate_id, payload.model_dump(exclude_unset=True)
    )


@router.get("/candidates/{candidate_id}/resumes", response_model=ResumeVersionList)
def resumes(
    tenant_id: UUID,
    candidate_id: UUID,
    actor: Actor,
    services: Services,
    limit: Limit = 20,
    offset: Offset = 0,
) -> dict[str, Any]:
    return services.candidates.resumes(actor, tenant_id, candidate_id, limit, offset)


@router.get(
    "/cv-uploads/{upload_id}/file",
    response_class=Response,
    responses={
        200: {
            "content": {"application/octet-stream": {}},
            "description": "Original CV, attachment download",
        }
    },
)
def original(tenant_id: UUID, upload_id: UUID, actor: Actor, services: Services) -> Response:
    content, mime = services.candidates.file(actor, tenant_id, upload_id)
    extension = {
        "application/pdf": "pdf",
        "application/msword": "doc",
        "image/jpeg": "jpg",
        "image/png": "png",
    }.get(mime, "docx")
    return Response(
        content,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="cv.{extension}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/identity-reviews", response_model=IdentityList)
def reviews(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    return services.candidates.reviews(actor, tenant_id, limit, offset)


@router.get("/identity-reviews/{review_id}", response_model=IdentityRead)
def review(tenant_id: UUID, review_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return services.candidates.review(actor, tenant_id, review_id)


@router.post("/identity-reviews/{review_id}/resolve", response_model=IdentityRead, status_code=202)
def resolve(
    tenant_id: UUID,
    review_id: UUID,
    payload: IdentityResolve,
    key: RequestKey,
    actor: Actor,
    services: Services,
) -> dict[str, Any]:
    return services.candidates.resolve(
        actor, tenant_id, review_id, payload.model_dump(exclude_none=True), key
    )
