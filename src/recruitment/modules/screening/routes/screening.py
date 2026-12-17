from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query

from recruitment.common.api.services import Services
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.intake.routes.recruitment import RequestKey
from recruitment.modules.screening.controllers import outreach, question_sets, results
from recruitment.modules.screening.services.screening_dashboard import (
    InvitationCopy,
    ScreeningActionInput,
)

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Screening"])
public_router = APIRouter(prefix="/api/v1", tags=["Screening booking"])
public_router.add_api_route(
    "/screening-bookings/{token}", outreach.booking_preview, methods=["GET"]
)
public_router.add_api_route("/screening-bookings/{token}", outreach.book, methods=["POST"])
public_router.add_api_route(
    "/screening-bookings/{token}/withdraw", outreach.withdraw, methods=["POST"]
)
public_router.add_api_route("/webhooks/composio", outreach.webhook, methods=["POST"])
router.add_api_route("/ats/applications/{application}/invite", outreach.invite, methods=["POST"])
router.add_api_route(
    "/ats/applications/{application}/start-ai", outreach.start_ai, methods=["POST"]
)
router.add_api_route("/ats/mailbox", outreach.mailbox_status, methods=["GET"])
router.add_api_route("/ats/mailbox/connect", outreach.connect_mailbox, methods=["POST"])
router.add_api_route("/ats/mailbox/callback", outreach.finish_mailbox, methods=["POST"])
router.add_api_route(
    "/ats/screenings/{screening}/test-link", outreach.test_booking_link, methods=["GET"]
)
router.add_api_route("/ats/screenings/{screening}", results.review, methods=["GET"])
router.add_api_route(
    "/ats/screenings/{screening}/attempts/{attempt}", results.transcript, methods=["GET"]
)
router.add_api_route(
    "/ats/screenings/{screening}/attempts/{attempt}/audio", results.audio, methods=["GET"]
)
router.add_api_route("/ats/question-sets", question_sets.read, methods=["GET"])
router.add_api_route("/ats/question-sets", question_sets.publish, methods=["POST"], status_code=201)
router.add_api_route("/ats/question-sets/import", question_sets.extract, methods=["POST"])
router.add_api_route(
    "/ats/question-sets/{question_set}/assign", question_sets.assign, methods=["POST"]
)


@router.get("/screening-requests")
def requests(
    tenant_id: UUID,
    actor: Actor,
    services: Services,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    return services.screening.list(actor, tenant_id, limit, offset)


@router.get("/screening-requests/{request_id}")
def detail(tenant_id: UUID, request_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    return services.screening.detail(actor, tenant_id, request_id)


@router.post("/screening-requests/{request_id}/actions")
def actions(
    tenant_id: UUID,
    request_id: UUID,
    payload: ScreeningActionInput,
    key: RequestKey,
    actor: Actor,
    services: Services,
) -> dict[str, Any]:
    return services.screening.act(actor, tenant_id, request_id, payload, key)


@router.get("/screening-settings")
def invitation_copy(tenant_id: UUID, actor: Actor, services: Services) -> InvitationCopy:
    return services.screening.edit_copy(actor, tenant_id)


@router.patch("/screening-settings")
def change_invitation_copy(
    tenant_id: UUID,
    payload: InvitationCopy,
    actor: Actor,
    services: Services,
) -> InvitationCopy:
    return services.screening.edit_copy(actor, tenant_id, payload)
