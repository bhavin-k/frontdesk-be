from fastapi import APIRouter

from recruitment.modules.screening.controllers import (
    outreach,
    question_sets,
    results,
    voice_settings,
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
public_router.add_api_route(
    "/screening-bookings/{token}/consent", outreach.consent_state, methods=["GET"]
)
public_router.add_api_route(
    "/screening-bookings/{token}/withdraw-consent", outreach.withdraw_consent, methods=["POST"]
)
public_router.add_api_route("/webhooks/composio", outreach.webhook, methods=["POST"])
router.add_api_route("/ats/applications/{application}/invite", outreach.invite, methods=["POST"])
router.add_api_route(
    "/ats/applications/{application}/start-ai", outreach.start_ai, methods=["POST"]
)
router.add_api_route("/ats/mailbox", outreach.mailbox_status, methods=["GET"])
router.add_api_route("/ats/mailbox/connect", outreach.connect_mailbox, methods=["POST"])
router.add_api_route("/ats/mailbox/callback", outreach.finish_mailbox, methods=["POST"])
router.add_api_route("/ats/mailbox/primary", outreach.select_mailbox, methods=["POST"])
router.add_api_route("/ats/mailbox/disconnect", outreach.disconnect_mailbox, methods=["POST"])
router.add_api_route("/voice-settings", voice_settings.read, methods=["GET"])
router.add_api_route("/voice-settings", voice_settings.choose, methods=["PATCH"])
router.add_api_route("/voice-settings/keys", voice_settings.save_key, methods=["POST"])
router.add_api_route(
    "/voice-settings/keys/{provider}", voice_settings.delete_key, methods=["DELETE"]
)
router.add_api_route("/voice-settings/{provider}/voices", voice_settings.voices, methods=["GET"])
router.add_api_route("/voice-settings/{provider}/sample", voice_settings.sample, methods=["GET"])
router.add_api_route("/ats/screenings", results.catalog, methods=["GET"])
router.add_api_route(
    "/ats/screenings/{screening}/test-link", outreach.test_booking_link, methods=["GET"]
)
router.add_api_route("/ats/screenings/{screening}", results.review, methods=["GET"])
router.add_api_route(
    "/ats/screenings/{screening}/withdraw-consent", results.withdraw_consent, methods=["POST"]
)
router.add_api_route(
    "/ats/screenings/{screening}/attempts/{attempt}", results.transcript, methods=["GET"]
)
router.add_api_route(
    "/ats/screenings/{screening}/attempts/{attempt}/audio", results.audio, methods=["GET"]
)
router.add_api_route(
    "/ats/screenings/{screening}/attempts/{attempt}/waveform", results.waveform, methods=["GET"]
)
router.add_api_route(
    "/ats/screenings/{screening}/attempts/{attempt}/align",
    results.retry_alignment,
    methods=["POST"],
)
router.add_api_route("/ats/question-sets", question_sets.read, methods=["GET"])
router.add_api_route("/ats/question-sets", question_sets.publish, methods=["POST"], status_code=201)
router.add_api_route("/ats/question-sets/{question_set}", question_sets.detail, methods=["GET"])
router.add_api_route("/ats/question-sets/import", question_sets.extract, methods=["POST"])
router.add_api_route(
    "/ats/openings/{opening}/screening-information",
    question_sets.configure_information,
    methods=["PATCH"],
)
router.add_api_route(
    "/ats/question-sets/{question_set}/assign", question_sets.assign, methods=["POST"]
)
