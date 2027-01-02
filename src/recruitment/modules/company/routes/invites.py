from typing import Any
from uuid import UUID

from fastapi import APIRouter, Response

from recruitment.common.api.schemas import InviteAccepted, InviteCreate, InviteRead
from recruitment.common.api.services import Services
from recruitment.modules.auth.routes.dependencies import Actor, ClientAddress

router = APIRouter(prefix="/api/v1", tags=["Businesses"])


@router.get("/tenants/{tenant_id}/member-invites", response_model=list[InviteRead])
def invites(tenant_id: UUID, actor: Actor, services: Services) -> list[dict[str, Any]]:
    return services.invites.history(actor, tenant_id)


@router.post("/tenants/{tenant_id}/member-invites", response_model=InviteRead, status_code=201)
def invite(
    tenant_id: UUID,
    payload: InviteCreate,
    actor: Actor,
    client: ClientAddress,
    services: Services,
) -> dict[str, Any]:
    services.accounts.limit_client("invite", str(payload.email), client)
    return services.invites.send(actor, tenant_id, str(payload.email), payload.role)


@router.delete("/tenants/{tenant_id}/member-invites/{invite_id}", status_code=204)
def cancel_invite(tenant_id: UUID, invite_id: UUID, actor: Actor, services: Services) -> Response:
    services.invites.cancel(actor, tenant_id, invite_id)
    return Response(status_code=204)


@router.post("/member-invites/{invite_id}/accept", response_model=InviteAccepted)
def accept_invite(invite_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return services.invites.accept(actor, invite_id)
