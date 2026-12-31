from typing import Any
from uuid import UUID

from fastapi import APIRouter, Response

from recruitment.common.api.schemas import (
    MemberCreate,
    MemberRead,
    RetentionPatch,
    RetentionRead,
    TenantCreate,
    TenantRead,
)
from recruitment.common.api.services import Services
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.company.models.workspace_rules import MemberRoleUpdate, ScreeningHours

router = APIRouter(prefix="/api/v1/tenants", tags=["Businesses"])


@router.patch("/{tenant_id}/members/{user_id}", response_model=MemberRead)
def member_role(
    tenant_id: UUID, user_id: UUID, payload: MemberRoleUpdate, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.tenants.set_role(actor, tenant_id, user_id, payload.role)


@router.post("", response_model=TenantRead, status_code=201)
def create_tenant(payload: TenantCreate, actor: Actor, services: Services) -> dict[str, Any]:
    services.accounts.require_verified(
        actor.user_id, "Verify your email address before creating a workspace."
    )
    return services.tenants.create(actor, payload.name)


@router.get("/{tenant_id}", response_model=TenantRead)
def get_tenant(tenant_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return services.tenants.read(actor, tenant_id)


@router.get("/{tenant_id}/members", response_model=list[MemberRead])
def members(tenant_id: UUID, actor: Actor, services: Services) -> list[dict[str, Any]]:
    return services.tenants.members(actor, tenant_id)


@router.post("/{tenant_id}/members", response_model=MemberRead, status_code=201)
def add_member(
    tenant_id: UUID, payload: MemberCreate, actor: Actor, services: Services
) -> dict[str, Any]:
    services.accounts.require_verified(
        payload.user_id, "This person must verify their email address before joining."
    )
    return services.tenants.add_member(actor, tenant_id, payload.user_id)


@router.delete("/{tenant_id}/members/{user_id}", status_code=204)
def remove_member(tenant_id: UUID, user_id: UUID, actor: Actor, services: Services) -> Response:
    services.tenants.remove_member(actor, tenant_id, user_id)
    return Response(status_code=204)


@router.get("/{tenant_id}/screening-hours")
def screening_hours(tenant_id: UUID, actor: Actor, services: Services) -> ScreeningHours:
    return ScreeningHours.model_validate(services.tenants.screening_hours(actor, tenant_id))


@router.patch("/{tenant_id}/screening-hours")
def update_screening_hours(
    tenant_id: UUID, payload: ScreeningHours, actor: Actor, services: Services
) -> ScreeningHours:
    services.tenants.screening_hours(actor, tenant_id, payload.model_dump())
    return payload


@router.get("/{tenant_id}/retention-settings", response_model=RetentionRead)
def retention_settings(tenant_id: UUID, actor: Actor, services: Services) -> dict[str, int]:
    return services.tenants.retention(actor, tenant_id)


@router.patch("/{tenant_id}/retention-settings", response_model=RetentionRead)
def update_retention(
    tenant_id: UUID, payload: RetentionPatch, actor: Actor, services: Services
) -> dict[str, int]:
    return services.tenants.retention(
        actor, tenant_id, payload.model_dump(exclude_unset=True, exclude_none=True)
    )
