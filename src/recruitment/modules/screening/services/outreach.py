from contextlib import nullcontext
from datetime import UTC, datetime
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import enqueue, missing
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.candidates.models.profiles import extend_retention
from recruitment.modules.email.adapters.composio import TEST_MAILBOX_ADDRESS
from recruitment.modules.email.services.templates import candidate_subject
from recruitment.modules.screening.services.booking_tokens import (
    INVITE_LIFETIME,
    booking_token,
    token_hash,
)
from recruitment.modules.screening.services.information import requested_details


def secret(settings: Settings) -> str:
    key = settings.screening_link_secret
    if not key or not key.get_secret_value():
        raise AppError("BOOKING_UNAVAILABLE", "Screening links are not configured.", 503)
    return key.get_secret_value()


def active_mailbox(connection: Connection, tenant: UUID) -> Row | None:
    return connection.execute(
        """SELECT * FROM frontdesk.mailbox_connections
           WHERE tenant_id=%s AND status='active'
             AND composio_connected_account_id NOT LIKE 'fake:%%'
           ORDER BY is_primary DESC, created_at,id LIMIT 1""",
        (tenant,),
    ).fetchone()


def simulated_mailbox(connection: Connection, tenant: UUID, actor: UUID, sender: str) -> Row | None:
    mailbox = connection.execute(
        """SELECT * FROM frontdesk.mailbox_connections
           WHERE tenant_id=%s AND composio_connected_account_id=%s""",
        (tenant, f"fake:{tenant}"),
    ).fetchone()
    if mailbox:
        return mailbox
    return connection.execute(
        """INSERT INTO frontdesk.mailbox_connections (
               tenant_id,connected_by_member_id,provider,mailbox_address,composio_user_id,
               composio_connected_account_id,status,verified_at
           ) VALUES (%s,%s,'gmail',CASE WHEN EXISTS (
               SELECT FROM frontdesk.mailbox_connections WHERE tenant_id=%s
               AND provider='gmail' AND mailbox_address=%s
           ) THEN %s ELSE %s END,%s,%s,'active',now()) RETURNING *""",
        (
            tenant,
            actor,
            tenant,
            sender,
            TEST_MAILBOX_ADDRESS,
            sender,
            str(tenant),
            f"fake:{tenant}",
        ),
    ).fetchone()


def enqueue_message(
    connection: Connection,
    tenant: UUID,
    screening: Row,
    kind: str,
    body: str,
    *,
    parent: str | None = None,
    subject: str | None = None,
) -> None:
    key = f"screening:{screening['id']}:{kind}"
    message = uuid4()
    inserted = connection.execute(
        """INSERT INTO frontdesk.email_messages (
              tenant_id,id,thread_id,mailbox_id,direction,kind,internet_message_id,in_reply_to,
              send_key,from_address,to_address,subject,body_text,delivery_status
           ) VALUES (%s,%s,%s,%s,'outbound',%s,%s,%s,%s,%s,%s,%s,%s,'queued')
           ON CONFLICT (tenant_id,send_key) DO NOTHING RETURNING id""",
        (
            tenant,
            message,
            screening["email_thread_id"],
            screening["mailbox_id"],
            kind,
            f"<{message}@frontdesk.local>",
            parent,
            key,
            screening["mailbox_address"],
            screening["email"],
            candidate_subject(subject or screening["subject"]),
            body,
        ),
    ).fetchone()
    if inserted:
        enqueue(
            connection,
            tenant,
            "send_email",
            f"send:{message}",
            {
                "action": "send_screening_email",
                "message": str(message),
                "screening": str(screening["id"]),
            },
        )


def release_invite(
    database: SharedDatabase,
    settings: Settings,
    hr: ActorIdentity,
    application: UUID,
    *,
    replace_test: bool = False,
    connection_override: Connection | None = None,
) -> Row:
    if replace_test and settings.composio_mode != "live":
        raise AppError("EMAIL_TEST_MODE", "Enable live email delivery to send this invite.", 409)
    key = secret(settings)
    tenant, screening = hr.tenant_id, uuid4()
    now = datetime.now(UTC)
    with (
        nullcontext(connection_override) if connection_override else database.transaction()
    ) as connection:
        actor = ensure_member(connection, hr)
        lock(connection, f"ats-application:{tenant}:{application}")
        lock(connection, f"phase2-tenant:{tenant}")
        app = connection.execute(
            """SELECT a.*,c.email,c.full_name,c.phone_e164,c.email_opt_out_at,
                      o.title,o.status AS opening_status,o.screening_information_fields,
                      r.extracted_data->'facts'->>'phone' AS resume_phone,
                      a.automation_paused_at,
                      coalesce(o.screening_question_set_id,j.question_set_id) AS question_set
               FROM frontdesk.applications a
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,a.candidate_id)
               JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(a.tenant_id,a.opening_id)
               JOIN frontdesk.job_revisions j ON (j.tenant_id,j.id)=(a.tenant_id,a.job_revision_id)
               JOIN frontdesk.resume_revisions r
                 ON (r.tenant_id,r.id)=(a.tenant_id,a.resume_revision_id)
               WHERE a.tenant_id=%s AND a.id=%s
                 AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
                 AND (o.deadline_at IS NULL OR o.deadline_at>now()) FOR UPDATE OF a""",
            (tenant, application),
        ).fetchone()
        if not app:
            raise missing()
        current = connection.execute(
            """SELECT s.id,s.status, EXISTS (
                   SELECT 1 FROM frontdesk.email_messages m
                   WHERE (m.tenant_id,m.thread_id)=(s.tenant_id,s.email_thread_id)
                     AND m.kind='invite' AND m.delivery_status='sent'
                     AND starts_with(m.provider_message_id,'fake:')
               ) AS captured
               FROM frontdesk.screenings s WHERE s.tenant_id=%s AND s.application_id=%s
               AND s.status IN (
                   'invited','booked','in_progress','awaiting_rebooking','needs_recruiter'
               )
               ORDER BY s.created_at DESC,s.id DESC LIMIT 1""",
            (tenant, application),
        ).fetchone()
        if current and (not replace_test or not current["captured"]):
            return {"id": current["id"], "status": current["status"]}
        if current and current["status"] != "invited":
            raise AppError("SCREENING_ALREADY_ACTIVE", "This screening has already advanced.", 409)
        if app["stage"] != "shortlisted" or app["opening_status"] != "open":
            raise AppError(
                "INVITE_UNAVAILABLE", "Shortlist this candidate for an active opening.", 409
            )
        if not app["email"] or app["email_opt_out_at"]:
            raise AppError(
                "CONTACT_NEEDED", "Check the candidate’s contact details and preferences.", 409
            )
        if app["automation_paused_at"]:
            raise AppError(
                "AUTOMATION_PAUSED", "Resume automation before releasing screening.", 409
            )
        mailbox = (
            simulated_mailbox(connection, tenant, actor, settings.composio_test_sender)
            if settings.composio_mode == "fake"
            else active_mailbox(connection, tenant)
        )
        if not mailbox:
            raise AppError(
                "MAILBOX_RECONNECT", "Connect the recruiting inbox in Integrations.", 409
            )
        if current:
            connection.execute(
                """UPDATE frontdesk.screenings SET status='cancelled',updated_at=now()
                   WHERE tenant_id=%s AND id=%s""",
                (tenant, current["id"]),
            )
        title = " ".join(app["title"].split())[:140]
        subject = f"Screening invitation: {title}"
        thread = uuid4()
        connection.execute(
            """INSERT INTO frontdesk.email_threads (
                   tenant_id,id,mailbox_id,candidate_id,provider_thread_id,subject
               ) VALUES (%s,%s,%s,%s,%s,%s)""",
            (tenant, thread, mailbox["id"], app["candidate_id"], f"pending:{screening}", subject),
        )
        expiry = now + INVITE_LIFETIME
        pending = requested_details(app)
        connection.execute(
            """INSERT INTO frontdesk.screenings (
                   tenant_id,id,application_id,candidate_id,opening_id,job_revision_id,
                   resume_revision_id,email_thread_id,question_set_id,booking_token_hash,
                   booking_token_expires_at,information_pending,information_prepared
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                tenant,
                screening,
                application,
                app["candidate_id"],
                app["opening_id"],
                app["job_revision_id"],
                app["resume_revision_id"],
                thread,
                app["question_set"],
                token_hash(booking_token(key, screening, expiry)),
                expiry,
                pending,
                not app["screening_information_fields"],
            ),
        )
        extend_retention(connection, tenant, app["candidate_id"])
        enqueue_message(
            connection,
            tenant,
            {
                "id": screening,
                "email_thread_id": thread,
                "mailbox_id": mailbox["id"],
                "mailbox_address": mailbox["mailbox_address"],
                "email": app["email"],
                "subject": subject,
            },
            "invite",
            f"Hello,\n\nThank you for applying for the {title} position. "
            "We’d like to invite you to a phone screening with our AI interviewer.\n\n"
            "Please use the link below to choose a convenient time and confirm your phone "
            "number. We’ll call you at the time you select.",
        )
    return {"id": screening, "status": "queued"}


def candidate_thread(connection: Connection, tenant: UUID, screening: UUID) -> Row | None:
    return connection.execute(
        """SELECT s.*,t.mailbox_id,t.subject,t.provider_thread_id,c.email,c.email_opt_out_at,
                  EXISTS (SELECT 1 FROM frontdesk.call_attempts ca WHERE ca.tenant_id=s.tenant_id
                            AND ca.screening_id=s.id AND ca.outcome='disconnected')
                        AS disconnected,
                  box.mailbox_address,box.provider,box.status AS mailbox_status,
                  box.composio_user_id,box.provider_sync_cursor,
                  box.composio_connected_account_id,a.stage AS application_stage,
                  a.automation_paused_at,o.status AS opening_status
           FROM frontdesk.screenings s JOIN frontdesk.email_threads t
             ON (t.tenant_id,t.id)=(s.tenant_id,s.email_thread_id)
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
           JOIN frontdesk.mailbox_connections box
             ON (box.tenant_id,box.id)=(t.tenant_id,t.mailbox_id)
           JOIN frontdesk.applications a ON (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
           JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(s.tenant_id,s.opening_id)
           WHERE s.tenant_id=%s AND s.id=%s
             AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())""",
        (tenant, screening),
    ).fetchone()


def event_payload(screening: UUID, action: str) -> Jsonb:
    return Jsonb({"action": action, "screening": str(screening)})
