from datetime import UTC, datetime
from uuid import UUID

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.email.adapters.composio import mailer
from recruitment.modules.screening.services.booking_tokens import (
    INVITE_LIFETIME,
    IST,
    booking_token,
    token_hash,
)
from recruitment.modules.screening.services.outreach import (
    candidate_thread,
    enqueue_message,
    secret,
)

DAILY_INVITES = 20
DAILY_SCREENING_EMAILS = 40
MAIL_MODE_RETRY_SECONDS = 300


class MailDeferred(Exception):
    def __init__(self, seconds: int) -> None:
        self.seconds = seconds


def booking_url(settings: Settings, thread: Row) -> str:
    token = booking_token(secret(settings), thread["id"], thread["booking_token_expires_at"])
    return f"{settings.public_app_url.rstrip('/')}/screening-booking/{token}"


def can_send(thread: Row) -> bool:
    return bool(
        thread["email"]
        and not thread["email_opt_out_at"]
        and thread["application_stage"] in {"shortlisted", "screening"}
        and thread["opening_status"] == "open"
        and thread["mailbox_status"] == "active"
        and thread["status"] in {"invited", "booked", "awaiting_rebooking"}
    )


class ScreeningMailJobs:
    def __init__(self, database: SharedDatabase, settings: Settings) -> None:
        self.database, self.settings = database, settings

    def settle(self, tenant: UUID, message: UUID, status: str, code: str | None = None) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status=%s,provider_error_code=%s
                   WHERE tenant_id=%s AND id=%s AND delivery_status<>'sent'""",
                (status, code, tenant, message),
            )

    def send(self, tenant: UUID, screening: UUID, message: UUID) -> None:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            thread = candidate_thread(connection, tenant, screening)
            record = connection.execute(
                """SELECT * FROM frontdesk.email_messages WHERE tenant_id=%s AND id=%s
                   AND direction='outbound' FOR UPDATE""",
                (tenant, message),
            ).fetchone()
            if not thread or not record or record["thread_id"] != thread["email_thread_id"]:
                return
            if record["delivery_status"] in {"sent", "failed"}:
                return
            simulated = thread["composio_connected_account_id"].startswith("fake:")
            if self.settings.composio_mode == "fake" and not simulated:
                raise MailDeferred(MAIL_MODE_RETRY_SECONDS)
            if self.settings.composio_mode == "live" and simulated:
                connection.execute(
                    """UPDATE frontdesk.email_messages SET delivery_status='failed',
                              provider_error_code='MAILBOX_RECONNECT'
                       WHERE tenant_id=%s AND id=%s""",
                    (tenant, message),
                )
                return
            if not can_send(thread) or thread["email"] != record["to_address"]:
                connection.execute(
                    """UPDATE frontdesk.email_messages SET delivery_status='failed',
                              provider_error_code='SCREENING_NOT_ELIGIBLE'
                       WHERE tenant_id=%s AND id=%s""",
                    (tenant, message),
                )
                return
            reconcile = record["delivery_status"] in {"sending", "unknown"}
            if not reconcile and self.settings.composio_mode == "live":
                lock(connection, f"ats-mailbox:{thread['mailbox_address'].casefold()}")
                day_count = connection.execute(
                    """SELECT count(sent_at) AS total,
                             count(sent_at) FILTER (WHERE kind='invite') AS invites,
                             coalesce(max(sent_at)>now()-interval '1 minute',false) AS too_recent,
                             coalesce(bool_or(delivery_status='sending'),false) AS in_flight
                       FROM frontdesk.email_messages
                       WHERE lower(from_address)=%s AND direction='outbound'
                         AND (delivery_status='sending' OR
                              (delivery_status='sent' AND sent_at>now()-interval '24 hours'))""",
                    (thread["mailbox_address"].casefold(),),
                ).fetchone()
                local = datetime.now(UTC).astimezone(IST)
                if local.weekday() >= 5 or not 9 <= local.hour < 19:
                    raise MailDeferred(3600)
                if day_count and (
                    day_count["total"] >= DAILY_SCREENING_EMAILS
                    or record["kind"] == "invite"
                    and day_count["invites"] >= DAILY_INVITES
                ):
                    raise MailDeferred(3600)
                if day_count and (day_count["too_recent"] or day_count["in_flight"]):
                    raise MailDeferred(60)
            if not reconcile and record["kind"] == "invite":
                expiry = datetime.now(UTC) + INVITE_LIFETIME
                connection.execute(
                    """UPDATE frontdesk.screenings SET booking_token_hash=%s,
                              booking_token_expires_at=%s,updated_at=now()
                       WHERE tenant_id=%s AND id=%s""",
                    (
                        token_hash(booking_token(secret(self.settings), screening, expiry)),
                        expiry,
                        tenant,
                        screening,
                    ),
                )
                thread["booking_token_expires_at"] = expiry
            if record["kind"] != "invite" and not record["in_reply_to"]:
                invite = connection.execute(
                    """SELECT internet_message_id FROM frontdesk.email_messages
                       WHERE tenant_id=%s AND thread_id=%s AND kind='invite'
                         AND delivery_status='sent'""",
                    (tenant, thread["email_thread_id"]),
                ).fetchone()
                record["in_reply_to"] = invite and invite["internet_message_id"]
            connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status='sending'
                   WHERE tenant_id=%s AND id=%s""",
                (tenant, message),
            )

        adapter = mailer(self.settings)
        if reconcile:
            try:
                result = adapter.reconcile(thread, record)
            except (AppError, ProviderError):
                result = None
            if not result:
                self.settle(tenant, message, "unknown", "DELIVERY_UNCONFIRMED")
                raise ProviderError("DELIVERY_UNCONFIRMED", retryable=True)
        else:
            body = record["body_text"]
            if record["kind"] in {"invite", "rebook", "followup1", "followup2"} or record[
                "kind"
            ].startswith(("reply_booking:", "away_resume:")):
                body += "\n\n" + booking_url(self.settings, thread)
            try:
                result = adapter.send(
                    thread, {**record, "provider_thread_id": thread["provider_thread_id"]}, body
                )
            except AppError as error:
                self.settle(tenant, message, "failed", error.code)
                if error.code == "MAILBOX_RECONNECT":
                    with self.database.transaction() as connection:
                        connection.execute(
                            """UPDATE frontdesk.mailbox_connections SET status='reconnect_required'
                               WHERE tenant_id=%s AND id=%s AND status='active'""",
                            (tenant, thread["mailbox_id"]),
                        )
                return
            except ProviderError:
                self.settle(tenant, message, "unknown", "DELIVERY_UNCONFIRMED")
                raise
        if not result.get("id") or not result.get("threadId"):
            self.settle(tenant, message, "unknown", "DELIVERY_UNCONFIRMED")
            raise ProviderError("DELIVERY_UNCONFIRMED", retryable=True)
        with self.database.transaction() as connection:
            connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status='sent',sent_at=now(),
                          provider_message_id=%s,provider_error_code=NULL
                   WHERE tenant_id=%s AND id=%s""",
                (result["id"], tenant, message),
            )
            connection.execute(
                """UPDATE frontdesk.email_threads SET provider_thread_id=%s,last_message_at=now()
                   WHERE tenant_id=%s AND id=%s
                     AND (provider_thread_id LIKE 'pending:%%' OR provider_thread_id=%s)""",
                (result["threadId"], tenant, thread["email_thread_id"], result["threadId"]),
            )
            if record["kind"] == "invite":
                for kind, hours in (("followup1", 24), ("followup2", 48), ("invite_expiry", 168)):
                    enqueue(
                        connection,
                        tenant,
                        "screening_follow_up",
                        f"{kind}:{screening}",
                        {"action": "screening_timer", "screening": str(screening), "kind": kind},
                    )
                    connection.execute(
                        """UPDATE frontdesk.workflow_jobs SET run_at=now()+%s * interval '1 hour'
                           WHERE tenant_id=%s AND dedupe_key=%s AND status='queued'""",
                        (hours, tenant, f"phase2:{kind}:{screening}"),
                    )

    def timer(self, tenant: UUID, screening: UUID, kind: str) -> None:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            thread = candidate_thread(connection, tenant, screening)
            if kind == "call_missed" and thread and thread["status"] == "awaiting_rebooking":
                if not can_send(thread):
                    return
                expiry = datetime.now(UTC) + INVITE_LIFETIME
                token = booking_token(secret(self.settings), screening, expiry)
                connection.execute(
                    """UPDATE frontdesk.screenings SET booking_token_hash=%s,
                              booking_token_expires_at=%s,finalized_at=NULL,updated_at=now()
                       WHERE tenant_id=%s AND id=%s AND status='awaiting_rebooking'""",
                    (token_hash(token), expiry, tenant, screening),
                )
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    "rebook",
                    "We missed you. Choose a new time if you would like to continue.",
                )
                return
            if not thread or thread["status"] != "invited":
                return
            if kind == "invite_expiry":
                connection.execute(
                    """UPDATE frontdesk.screenings SET status='expired',updated_at=now()
                       WHERE tenant_id=%s AND id=%s AND status='invited'
                         AND booking_token_expires_at<=now()""",
                    (tenant, screening),
                )
                return
            if not can_send(thread):
                return
            reply = connection.execute(
                """SELECT id,kind,internet_message_id FROM frontdesk.email_messages
                   WHERE tenant_id=%s AND thread_id=%s AND direction='inbound'
                   ORDER BY created_at DESC,id DESC LIMIT 1""",
                (tenant, thread["email_thread_id"]),
            ).fetchone()
            if (
                reply
                and reply["kind"] == "reply:out_of_office"
                and kind == f"away_resume:{reply['id']}"
                and thread["booking_token_expires_at"] > datetime.now(UTC)
            ):
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    kind,
                    "If you are still interested, choose a time for your screening.",
                    parent=reply["internet_message_id"],
                )
            elif not reply and kind in {"followup1", "followup2"}:
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    kind,
                    "A reminder to book your Frontdesk screening if you are interested.",
                )

    def reminder(self, tenant: UUID, screening: UUID, booking: UUID, label: str) -> None:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            thread = candidate_thread(connection, tenant, screening)
            if not thread or not can_send(thread):
                return
            slot = connection.execute(
                """SELECT id FROM frontdesk.screening_bookings
                   WHERE tenant_id=%s AND screening_id=%s AND id=%s AND status='booked'
                     AND consent_withdrawn_at IS NULL AND starts_at>now()""",
                (tenant, screening, booking),
            ).fetchone()
            if slot:
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    f"reminder:{booking}",
                    f"Your screening is scheduled for {label}.",
                )
