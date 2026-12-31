from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.email.services import mailbox_connection
from recruitment.modules.screening.schemas.outreach import (
    BookScreening,
    ConnectMailbox,
    MailboxConnectionCallback,
    SelectMailbox,
    SendScreeningInvite,
)
from recruitment.modules.screening.services import booking, consent, outreach
from recruitment.modules.screening.services.screening_mail_jobs import booking_url


def config(feature: Feature) -> Settings:
    if not feature.settings:
        raise AppError("SCREENING_UNAVAILABLE", "Screening is unavailable.", 503)
    return feature.settings


def invite(
    application: UUID, hr: HR, feature: Feature, payload: SendScreeningInvite | None = None
) -> Row:
    return outreach.release_invite(
        feature.database,
        config(feature),
        hr,
        application,
        replace_test=bool(payload and payload.replace_test),
    )


def mailbox_status(hr: HR, feature: Feature) -> Row:
    mailbox_connection.require_admin(hr)
    settings = config(feature)
    with feature.database.transaction() as connection:
        rows = connection.execute(
            """SELECT id,provider,mailbox_address AS address,status,is_primary,
                      provider='outlook' AND provider_sync_cursor IS NOT NULL AS is_shared
               FROM frontdesk.mailbox_connections WHERE tenant_id=%s
                 AND status IN ('active','reconnect_required')
                 AND composio_connected_account_id NOT LIKE 'fake:%%'
               ORDER BY provider,is_primary DESC,created_at""",
            (hr.tenant_id,),
        ).fetchall()
    return {
        "mailboxes": rows,
        "mode": settings.composio_mode,
        "shared_outlook_available": bool(settings.composio_outlook_shared_auth_config_id),
    }


def connect_mailbox(hr: HR, feature: Feature, payload: ConnectMailbox | None = None) -> Row:
    return mailbox_connection.start(
        config(feature),
        hr,
        payload.provider if payload else "gmail",
        payload.shared_address if payload else None,
    )


def finish_mailbox(payload: MailboxConnectionCallback, hr: HR, feature: Feature) -> Row:
    return mailbox_connection.finish(
        feature.database, config(feature), hr, payload.state, payload.provider
    )


def select_mailbox(payload: SelectMailbox, hr: HR, feature: Feature) -> Row:
    return mailbox_connection.select_primary(feature.database, hr, payload.mailbox_id)


def disconnect_mailbox(payload: SelectMailbox, hr: HR, feature: Feature) -> Row:
    return mailbox_connection.disconnect(feature.database, config(feature), hr, payload.mailbox_id)


def test_booking_link(screening: UUID, hr: HR, feature: Feature) -> Row:
    settings = config(feature)
    if settings.composio_mode != "fake":
        raise AppError("BOOKING_TEST_ONLY", "Open the invitation from the candidate inbox.", 404)
    with feature.database.transaction() as connection:
        thread = outreach.candidate_thread(connection, hr.tenant_id, screening)
        if not thread or not thread["booking_token_expires_at"]:
            raise AppError("BOOKING_UNAVAILABLE", "The booking invitation is unavailable.", 404)
        if thread["information_pending"] or not thread["information_prepared"]:
            raise AppError("INFORMATION_PENDING", "Waiting for candidate details.", 409)
        if not thread["question_set_id"] or thread["automation_paused_at"]:
            raise AppError("BOOKING_UNAVAILABLE", "Finish screening setup before booking.", 409)
    return {"url": booking_url(settings, thread)}


def start_ai(application: UUID, hr: HR, feature: Feature) -> Row:
    settings = config(feature)
    if not settings.ats_dial_enabled:
        raise AppError("CALLING_DISABLED", "AI calling is disabled in this environment.", 409)
    with feature.database.transaction() as connection:
        row = connection.execute(
            """SELECT s.id AS screening,b.id AS booking,b.starts_at,c.phone_e164
               FROM frontdesk.screenings s
               JOIN frontdesk.screening_bookings b
                 ON (b.tenant_id,b.screening_id)=(s.tenant_id,s.id)
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
               JOIN frontdesk.applications a ON (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
               WHERE s.tenant_id=%s AND s.application_id=%s AND a.stage='screening'
                 AND a.automation_paused_at IS NULL
                 AND s.status='booked' AND b.status='booked'
                 AND b.starts_at<=now() AND now()<b.ends_at AND b.consent_accepted_at IS NOT NULL
                 AND b.consent_withdrawn_at IS NULL AND c.phone_confirmed_at IS NOT NULL
                 AND c.email_opt_out_at IS NULL FOR UPDATE OF b""",
            (hr.tenant_id, application),
        ).fetchone()
        if not row:
            raise AppError(
                "CALL_NOT_READY", "The candidate must confirm a current screening slot.", 409
            )
        booking.queue_dial(
            connection,
            hr.tenant_id,
            row["screening"],
            row["booking"],
            row["phone_e164"],
            row["starts_at"],
        )
    return {"status": "queued", "id": row["screening"]}


def booking_preview(token: str, feature: Feature) -> Row:
    return booking.preview(feature.database, config(feature), token)


def book(token: str, payload: BookScreening, feature: Feature) -> Row:
    return booking.book(feature.database, config(feature), token, payload)


def withdraw(token: str, feature: Feature) -> Row:
    return booking.withdraw(feature.database, config(feature), token)


def consent_state(token: str, feature: Feature) -> Row:
    return consent.consent_state(feature.database, config(feature), token)


def withdraw_consent(token: str, feature: Feature) -> Row:
    return consent.withdraw_by_candidate(feature.database, config(feature), token)


async def webhook(request: Request, feature: Feature) -> JSONResponse:
    from recruitment.modules.email.services.composio_events import receive

    return JSONResponse(
        await receive(request, feature.database, config(feature)),
        status_code=202,
    )
