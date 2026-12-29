from datetime import datetime
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.email.services.templates import candidate_subject
from recruitment.modules.screening.services.booking_tokens import IST
from recruitment.modules.screening.services.information import authored_reply
from recruitment.modules.screening.services.outreach import active_mailbox, simulated_mailbox


def record_outcome_reply(
    connection: Connection, tenant: UUID, mailbox: Row, sender: str, message: Row
) -> bool:
    """Keep replies to human-interview and rejection emails on their exact application."""
    outcome = connection.execute(
        """SELECT t.id AS thread_id,a.id AS application_id
           FROM frontdesk.email_threads t
           JOIN frontdesk.email_messages m ON (m.tenant_id,m.thread_id,m.mailbox_id)
              =(t.tenant_id,t.id,t.mailbox_id)
           JOIN frontdesk.applications a ON a.tenant_id=t.tenant_id
              AND a.id::text=m.template_data->>'application_id' AND a.candidate_id=t.candidate_id
           WHERE t.tenant_id=%s AND t.mailbox_id=%s AND t.provider_thread_id=%s
              AND m.direction='outbound' AND m.delivery_status='sent'
              AND m.kind IN ('human_interview','screening_rejection','hr_message') AND
                lower(m.to_address)=%s
           ORDER BY m.sent_at DESC LIMIT 1""",
        (tenant, mailbox["id"], message["threadId"], sender),
    ).fetchone()
    if not outcome:
        return False
    saved = connection.execute(
        """INSERT INTO frontdesk.email_messages
           (tenant_id,thread_id,mailbox_id,direction,kind,provider_message_id,internet_message_id,
            from_address,to_address,subject,body_text,delivery_status,received_at,template_data)
           VALUES (%s,%s,%s,'inbound','candidate_reply',%s,%s,%s,%s,%s,%s,'received',
                   coalesce(%s::timestamptz,now()),%s)
           ON CONFLICT (tenant_id,mailbox_id,provider_message_id) DO NOTHING
           RETURNING received_at""",
        (
            tenant,
            outcome["thread_id"],
            mailbox["id"],
            message["id"],
            (message.get("internetMessageId") or "")[:250],
            sender,
            mailbox["mailbox_address"],
            message["subject"][:250],
            authored_reply(message["content"]),
            message.get("received_at"),
            Jsonb({"application_id": str(outcome["application_id"])}),
        ),
    ).fetchone()
    if saved:
        connection.execute(
            """UPDATE frontdesk.email_threads
               SET last_message_at=greatest(last_message_at,%s),updated_at=now()
               WHERE tenant_id=%s AND id=%s AND mailbox_id=%s""",
            (saved["received_at"], tenant, outcome["thread_id"], mailbox["id"]),
        )
    return True


def queue_outcome(
    connection: Connection,
    settings: Settings,
    tenant: UUID,
    actor: UUID,
    application: UUID,
    request: UUID,
    action: str,
    note: str,
    interview_at: datetime | None,
    *,
    subject_line: str | None = None,
    reply_to: UUID | None = None,
) -> None:
    candidate = connection.execute(
        """SELECT c.id,c.email,c.full_name,c.email_opt_out_at,o.title,t.name AS company
           FROM frontdesk.applications a
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,a.candidate_id)
           JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(a.tenant_id,a.opening_id)
           JOIN frontdesk.tenants t ON t.id=a.tenant_id
           WHERE a.tenant_id=%s AND a.id=%s""",
        (tenant, application),
    ).fetchone()
    if (
        candidate
        and action == "reject"
        and (not candidate["email"] or candidate["email_opt_out_at"])
    ):
        return
    if not candidate or not candidate["email"] or candidate["email_opt_out_at"]:
        raise AppError(
            "CONTACT_NEEDED", "Check the candidate's email and contact preferences.", 409
        )
    previous = None
    mailbox: Row | None
    if reply_to:
        previous = connection.execute(
            """SELECT b.*,t.id AS thread_id,t.subject,m.internet_message_id,m.provider_message_id
               FROM frontdesk.email_messages m
               JOIN frontdesk.email_threads t ON (t.tenant_id,t.id)=(m.tenant_id,m.thread_id)
               JOIN frontdesk.mailbox_connections b ON (b.tenant_id,b.id)=(m.tenant_id,m.mailbox_id)
               WHERE m.tenant_id=%s AND m.id=%s AND t.candidate_id=%s
                 AND m.delivery_status IN ('received','sent') AND b.status='active'
                 AND lower(CASE WHEN m.direction='inbound' THEN m.from_address ELSE
                   m.to_address END)=%s
                 AND (m.template_data->>'application_id'=%s::text OR EXISTS (
                    SELECT 1 FROM frontdesk.screenings s WHERE s.tenant_id=m.tenant_id
                    AND s.application_id=%s AND s.email_thread_id=m.thread_id))""",
            (tenant, reply_to, candidate["id"], candidate["email"], application, application),
        ).fetchone()
        if not previous:
            raise AppError(
                "INVALID_REPLY", "Check the recipient and reconnect the original inbox.", 409
            )
        mailbox = previous
    elif action == "reschedule_interview":
        previous = connection.execute(
            """SELECT b.*,t.id AS thread_id,t.subject,m.delivery_status,m.to_address,
                      m.internet_message_id
               FROM frontdesk.email_messages m
               JOIN frontdesk.email_threads t ON (t.tenant_id,t.id)=(m.tenant_id,m.thread_id)
               JOIN frontdesk.mailbox_connections b ON (b.tenant_id,b.id)=(m.tenant_id,m.mailbox_id)
               WHERE m.tenant_id=%s AND m.template_data->>'application_id'=%s::text
                 AND t.candidate_id=%s AND m.direction='outbound' AND m.kind='human_interview'
                 AND m.delivery_status='sent'
                 AND NOT EXISTS (SELECT 1 FROM frontdesk.email_messages pending
                     WHERE pending.tenant_id=m.tenant_id AND pending.thread_id=m.thread_id
                       AND pending.kind='human_interview' AND pending.direction='outbound'
                       AND pending.delivery_status IN ('queued','sending','unknown'))
               ORDER BY m.created_at DESC,m.id DESC LIMIT 1""",
            (tenant, application, candidate["id"]),
        ).fetchone()
        if not previous:
            raise AppError(
                "INTERVIEW_INVITE_PENDING", "Wait until the interview invitation is sent.", 409
            )
        if previous["to_address"] != candidate["email"]:
            raise AppError(
                "CONTACT_CHANGED",
                "The interview recipient has changed. Check the contact details.",
                409,
            )
        mailbox = previous if previous["status"] == "active" else None
    else:
        mailbox = (
            simulated_mailbox(connection, tenant, actor, settings.composio_test_sender)
            if settings.composio_mode == "fake"
            else active_mailbox(connection, tenant)
        )
    if not mailbox:
        raise AppError(
            "MAILBOX_RECONNECT", "Connect a recruiting inbox before sending the decision.", 409
        )
    name = candidate["full_name"] or "there"
    title = " ".join(candidate["title"].split())[:140]
    company = candidate["company"]
    if subject_line is not None:
        if not subject_line.strip() or not note.strip():
            raise AppError("EMPTY_MAIL", "Enter a subject and message.", 422)
        subject = previous["subject"] if previous else subject_line.strip()
        body = note.strip()
        kind = "hr_message"
    elif action in {"interview", "reschedule_interview"}:
        assert interview_at is not None
        when = interview_at.astimezone(IST).strftime("%A, %d %B %Y at %I:%M %p IST")
        subject = previous["subject"] if previous else f"Interview invitation — {title}"
        introduction = (
            f"Your interview for {title} at {company} has been rescheduled. "
            "Please use the updated time below."
            if previous
            else f"Thank you for completing the screening process for {title} "
            f"at {company}. We are pleased to invite you to the next interview round."
        )
        body = (
            f"Hi {name},\n\n{introduction}\n\n"
            f"Interview time: {when}\n\n{note.strip()}\n\n"
            "Please reply if you need to discuss the timing.\n\n"
            f"Best regards,\n{company} recruitment team"
        )
        kind = "human_interview"
    else:
        subject = f"Application update — {title}"
        body = (
            f"Hi {name},\n\nThank you for your time and interest in the {title} role at "
            f"{company}. After reviewing your application, we have decided to move forward "
            "with other candidates at this stage. We appreciate the effort you put into "
            f"the process and wish you the very best.\n\nKind regards,\n{company} recruitment team"
        )
        kind = "screening_rejection"
    subject = candidate_subject(subject)
    message = uuid4()
    in_reply_to = None
    if reply_to and previous:
        thread = previous["thread_id"]
        in_reply_to = previous["internet_message_id"]
    elif previous:
        thread = previous["thread_id"]
        parent = connection.execute(
            """SELECT internet_message_id FROM frontdesk.email_messages
               WHERE tenant_id=%s AND thread_id=%s AND mailbox_id=%s
                 AND internet_message_id<>'' AND delivery_status IN ('received','sent')
               ORDER BY coalesce(received_at,sent_at,created_at) DESC,id DESC LIMIT 1""",
            (tenant, thread, mailbox["id"]),
        ).fetchone()
        in_reply_to = parent["internet_message_id"] if parent else previous["internet_message_id"]
    else:
        thread = uuid4()
        connection.execute(
            """INSERT INTO frontdesk.email_threads
               (tenant_id,id,mailbox_id,candidate_id,provider_thread_id,subject,intake_status)
               VALUES (%s,%s,%s,%s,%s,%s,'closed')""",
            (tenant, thread, mailbox["id"], candidate["id"], f"pending:{message}", subject),
        )
    connection.execute(
        """INSERT INTO frontdesk.email_messages
           (tenant_id,id,thread_id,mailbox_id,direction,kind,internet_message_id,in_reply_to,send_key,
            from_address,to_address,subject,body_text,template_version,template_data,delivery_status)
           VALUES (%s,%s,%s,%s,'outbound',%s,%s,%s,%s,%s,%s,%s,%s,'frontdesk-v1',%s,'queued')""",
        (
            tenant,
            message,
            thread,
            mailbox["id"],
            kind,
            f"<{message}@frontdesk.local>",
            in_reply_to,
            f"application:{application}:{request}",
            mailbox["mailbox_address"],
            candidate["email"],
            subject,
            body,
            Jsonb(
                {
                    "application_id": str(application),
                    "action": action,
                    "actor": str(actor),
                    "interview_at": interview_at.isoformat() if interview_at else None,
                }
            ),
        ),
    )
    enqueue(
        connection,
        tenant,
        "send_email",
        f"send:{message}",
        {
            "action": "send_application_email",
            "application": str(application),
            "message": str(message),
        },
    )
