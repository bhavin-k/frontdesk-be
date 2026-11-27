from typing import Any
from uuid import UUID

from fastapi import APIRouter

from recruitment.api.dependencies import Actor, Services
from recruitment.api.recruitment import RequestKey
from recruitment.api.workspace import Limit, Offset
from recruitment.domain.communications import (
    EmailPreference,
    EmailPreview,
    EmailQueue,
    TemplateCreate,
    TemplateUpdate,
)
from recruitment.services.company_email import CompanyEmailService

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Company email"])


def service(services: Services) -> CompanyEmailService:
    return CompanyEmailService(services.tenants, services.recruitment.settings)


@router.get("/email-templates")
def templates(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    return service(services).templates(actor, tenant_id, limit, offset)


@router.post("/email-templates", status_code=201)
def create_template(
    tenant_id: UUID, payload: TemplateCreate, key: RequestKey, actor: Actor, services: Services
) -> dict[str, Any]:
    return service(services).save_template(actor, tenant_id, payload, key)


@router.patch("/email-templates/{id}")
def update_template(
    tenant_id: UUID, id: UUID, payload: TemplateUpdate, actor: Actor, services: Services
) -> dict[str, Any]:
    return service(services).save_template(actor, tenant_id, payload, id=id)


@router.post("/email-preview")
def preview(
    tenant_id: UUID, payload: EmailPreview, actor: Actor, services: Services
) -> dict[str, Any]:
    return service(services).preview(actor, tenant_id, payload)


@router.post("/email-messages", status_code=202)
def queue(
    tenant_id: UUID, payload: EmailQueue, key: RequestKey, actor: Actor, services: Services
) -> dict[str, Any]:
    return service(services).queue(actor, tenant_id, payload, key)


@router.get("/candidates/{id}/email-preference")
def preference(tenant_id: UUID, id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return service(services).preference(actor, tenant_id, id)


@router.patch("/candidates/{id}/email-preference")
def update_preference(
    tenant_id: UUID, id: UUID, payload: EmailPreference, actor: Actor, services: Services
) -> dict[str, Any]:
    return service(services).preference(actor, tenant_id, id, payload)
