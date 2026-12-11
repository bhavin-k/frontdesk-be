from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query

from recruitment.common.api.services import Services
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.intake.schemas.intake_schemas import (
    FolderList,
    IMAPConnect,
    IMAPCredentials,
    IntakeList,
    MailboxCreate,
    MailboxList,
    MailboxPatch,
    MailboxRead,
    MailProviderList,
    OAuthCallback,
    Provider,
)

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["CV intake"])
oauth = APIRouter(prefix="/api/v1/mailbox-oauth", tags=["Mailbox OAuth"])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=10000)]


@router.get("/mailbox-providers", response_model=MailProviderList)
def providers(tenant_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return services.mailboxes.capabilities(actor, tenant_id)


@router.get("/mailboxes", response_model=MailboxList)
def mailboxes(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    return services.mailboxes.list(actor, tenant_id, limit, offset)


@router.post("/mailboxes", response_model=MailboxRead, status_code=201)
def connect(
    tenant_id: UUID, payload: MailboxCreate, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.connect(actor, tenant_id, payload.provider)


@router.get("/mailboxes/{connection_id}", response_model=MailboxRead)
def mailbox(
    tenant_id: UUID, connection_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.get(actor, tenant_id, connection_id)


@router.post("/mailboxes/imap", response_model=MailboxRead, status_code=201)
def connect_imap(
    tenant_id: UUID, payload: IMAPConnect, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.connect_imap(
        actor, tenant_id, payload.email, payload.app_password.get_secret_value()
    )


@router.post("/mailboxes/{connection_id}/imap-credentials", response_model=MailboxRead)
def imap_credentials(
    tenant_id: UUID, connection_id: UUID, payload: IMAPCredentials, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.refresh_imap(
        actor,
        tenant_id,
        connection_id,
        payload.expected_generation,
        payload.app_password.get_secret_value(),
    )


@router.patch("/mailboxes/{connection_id}", response_model=MailboxRead)
def configure(
    tenant_id: UUID, connection_id: UUID, payload: MailboxPatch, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.configure(
        actor, tenant_id, connection_id, payload.model_dump(exclude_none=True)
    )


@router.delete("/mailboxes/{connection_id}", response_model=MailboxRead, status_code=202)
def disconnect(
    tenant_id: UUID, connection_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.disconnect(actor, tenant_id, connection_id)


@router.get("/mailboxes/{connection_id}/folders", response_model=FolderList)
def folders(
    tenant_id: UUID, connection_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.folders(actor, tenant_id, connection_id)


@router.post("/mailboxes/{connection_id}/sync", response_model=MailboxRead, status_code=202)
def synchronize(
    tenant_id: UUID, connection_id: UUID, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.sync(actor, tenant_id, connection_id)


@oauth.post("/{provider}/callback", response_model=MailboxRead)
def callback(
    provider: Provider, payload: OAuthCallback, actor: Actor, services: Services
) -> dict[str, Any]:
    return services.mailboxes.callback(actor, provider, payload.state, payload.code, payload.error)


@router.get("/mail-intake", response_model=IntakeList)
def intake(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    return services.candidates.intake(actor, tenant_id, limit, offset)
