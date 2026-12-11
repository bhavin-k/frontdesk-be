from typing import Any
from uuid import UUID

from fastapi import APIRouter, Form, UploadFile
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from recruitment.common.api.services import Services
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.careers.models.careers_rules import PublicApplication, PublicationUpdate
from recruitment.modules.careers.services.careers import CareersService
from recruitment.modules.company.routes.workspace import Limit, Offset
from recruitment.modules.document_processing.adapters.documents import MAX_BYTES
from recruitment.modules.intake.routes.recruitment import RequestKey

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}/openings/{opening_id}", tags=["Career site"])
public = APIRouter(prefix="/api/v1/public/jobs", tags=["Public careers"])


def service(services: Services) -> CareersService:
    return CareersService(services.db, services.tenants, services.recruitment.providers)


@router.get("/publication")
def publication(
    tenant_id: UUID, opening_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return service(services).publication(actor, tenant_id, opening_id)


@router.patch("/publication")
def publish(
    tenant_id: UUID, opening_id: UUID, payload: PublicationUpdate, actor: Actor, services: Services
) -> dict[str, Any]:
    return service(services).publish(actor, tenant_id, opening_id, payload)


@router.get("/public-applications")
def submissions(
    tenant_id: UUID,
    opening_id: UUID,
    actor: Actor,
    services: Services,
    limit: Limit = 20,
    offset: Offset = 0,
) -> dict[str, Any]:
    return service(services).submissions(actor, tenant_id, opening_id, limit, offset)


@public.get("")
def catalog(services: Services) -> dict[str, Any]:
    return {"items": service(services).catalog()}


@public.get("/{publication_id}")
def job(publication_id: UUID, services: Services) -> dict[str, Any]:
    from recruitment.common.services.persistence import missing

    rows = service(services).catalog(publication_id)
    if not rows:
        raise missing()
    return rows[0]


@public.post("/{publication_id}/apply", status_code=202)
def apply(
    publication_id: UUID,
    services: Services,
    file: UploadFile,
    key: RequestKey,
    payload: str = Form(max_length=32000),
) -> dict[str, Any]:
    try:
        submission = PublicApplication.model_validate_json(payload)
    except ValidationError as error:
        raise RequestValidationError(error.errors()) from None
    try:
        content = file.file.read(MAX_BYTES + 1)
        return service(services).apply(
            publication_id, submission, content, file.content_type or "", key
        )
    finally:
        file.file.close()
