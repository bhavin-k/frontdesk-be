from datetime import UTC, datetime
from math import ceil
from uuid import UUID

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.auth.services.platform_mail import PlatformMail, shared_tenant_accounts
from recruitment.modules.bulk_intake.models.records import JOB_PREFIX, enqueue
from recruitment.modules.cv_matching.services.matching import facts_for, scrub
from recruitment.modules.email.adapters.composio import AUTH_UNCONFIRMED, REJECTED, mailer
from recruitment.modules.email.services import mailbox_health
from recruitment.modules.screening.services.booking_tokens import (
    INVITE_LIFETIME,
    IST,
    booking_token,
    token_hash,
)
from recruitment.modules.screening.services.information import (
    MAX_INFORMATION_FOLLOW_UPS,
    extract_answers,
    mask_phone,
    open_information_handoff,
    request_body,
    save_answers,
)
from recruitment.modules.screening.services.outreach import (
    candidate_thread,
    enqueue_message,
    secret,
)

DAILY_INVITES = 20
DAILY_SCREENING_EMAILS = 40
MAIL_MODE_RETRY_SECONDS = 300
FOLLOW_UPS = {"followup1", "followup2"}
BOOKING_EMAILS = {"invite", "rebook", *FOLLOW_UPS}
BOOKING_EMAIL_PREFIXES = (
    "followup1:",
    "followup2:",
    "reply_booking:",
    "reply_reschedule:",
    "phone_change:",
    "away_resume:",
    "details_complete:",
    "rebook:",
)
TOKEN_EMAIL_PREFIXES = ("details_complete:", "rebook:", "reply_reschedule:", "phone_change:")
EXPIRABLE = ("invited", "awaiting_rebooking")


def issues_token(kind: str) -> bool:
    return kind == "invite" or kind.startswith(TOKEN_EMAIL_PREFIXES)


def schedule_expiry(
    connection: Connection, tenant: UUID, screening: UUID, expiry: datetime
) -> None:
    """Expire the screening when this booking link lapses.

    The key names the expiry, so a reissued link gets its own timer instead of being dropped.
    """
    kind = f"invite_expiry:{int(expiry.timestamp())}"
    key = f"{kind}:{screening}"
    enqueue(
        connection,
        tenant,
        "screening_follow_up",
        key,
        {"action": "screening_timer", "screening": str(screening), "kind": kind},
    )
    connection.execute(
        """UPDATE frontdesk.workflow_jobs SET run_at=%s
           WHERE tenant_id=%s AND dedupe_key=%s AND status='queued'""",
        (expiry, tenant, f"{JOB_PREFIX}{key}"),
    )


def follow_up_allowed(connection: Connection, tenant: UUID, thread: Row, kind: str) -> bool:
    if thread["status"] != "invited" or thread["handoff_status"] == "open":
        return False
    latest = connection.execute(
        """SELECT kind FROM frontdesk.email_messages
           WHERE tenant_id=%s AND thread_id=%s AND direction='inbound'
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (tenant, thread["email_thread_id"]),
    ).fetchone()
    if thread["information_pending"]:
        return not latest and kind in FOLLOW_UPS
    if latest and latest["kind"] in {"reply:out_of_office", "reply:human", "candidate_reply"}:
        return False
    # The initial request for details and the later booking link have separate clocks.
    link = connection.execute(
        """SELECT id FROM frontdesk.email_messages WHERE tenant_id=%s AND thread_id=%s
           AND kind LIKE 'details_complete:%%' AND delivery_status='sent'
           ORDER BY sent_at DESC,id DESC LIMIT 1""",
        (tenant, thread["email_thread_id"]),
    ).fetchone()
    return kind.partition(":")[2] == (str(link["id"]) if link else "") and (
        thread["booking_token_expires_at"] > datetime.now(UTC)
    )


def clock_time(moment: datetime) -> str:
    return moment.astimezone(IST).strftime("%I:%M %p").lstrip("0")


def missed_call_body(calls: list[Row]) -> str:
    """Name the masked number and attempt times so a candidate can spot a wrong number."""
    if not calls:
        return "We missed you. Choose a new time if you would like to continue."
    if calls[-1]["outcome"] == "callback_requested":
        return (
            "Hello,\n\nThanks for letting us know it wasn't a good time to talk. "
            "Please choose a new time for your phone screening."
        )
    first, last = calls[0]["called_at"], calls[-1]["called_at"]
    day = first.astimezone(IST).strftime("%d %b").lstrip("0")
    when = (
        f"once at {clock_time(first)} IST on {day}"
        if len(calls) == 1
        else f"{len(calls)} times between {clock_time(first)} and {clock_time(last)} IST on {day}"
    )
    return (
        f"Hello,\n\nWe tried calling you on {mask_phone(calls[-1]['to_phone_e164'])} {when}, "
        "but couldn't reach you. If you'd still like to continue, please choose a new time "
        "for your phone screening.\n\n"
        "Wrong number? You can change it when you pick a new time."
    )


def missed_call_subject(calls: list[Row], role: str) -> str:
    if calls and calls[-1]["outcome"] == "callback_requested":
        return f"Choose a new time for your {role} screening"
    return f"We couldn't reach you for your {role} screening"


class MailDeferred(Exception):
    def __init__(self, seconds: int) -> None:
        self.seconds = seconds


def booking_url(settings: Settings, thread: Row) -> str:
    token = booking_token(secret(settings), thread["id"], thread["booking_token_expires_at"])
    return f"{settings.public_app_url.rstrip('/')}/screening-booking/{token}"


def can_send(thread: Row, *, flagged: bool = False) -> bool:
    return bool(
        thread["email"]
        and not thread["email_opt_out_at"]
        and thread["application_stage"] in {"shortlisted", "screening"}
        and thread["opening_status"] == "open"
        and thread["mailbox_status"] == "active"
        and (
            thread["status"] in {"invited", "booked", "awaiting_rebooking"}
            or flagged
            and thread["status"] == "needs_recruiter"
            and thread["handoff_status"] == "open"
        )
    )


class ScreeningMailJobs:
    def __init__(self, database: SharedDatabase, settings: Settings) -> None:
        self.database, self.settings = database, settings
        # The workspace inbox may be the broken one, so its admins hear from the platform.
        self.platform = PlatformMail(settings, shared_tenant_accounts(database))

    def notify_reconnect(self, tenant: UUID, mailbox: UUID, member: UUID) -> None:
        mailbox_health.notify_admin(
            self.database, self.settings, self.platform.send, tenant, mailbox, member
        )

    def prepare_information(
        self, tenant: UUID, screening: UUID, message: UUID, sarvam: SarvamDocuments
    ) -> None:
        """Check the saved CV for opening-specific answers before the first email."""
        with self.database.transaction() as connection:
            thread = candidate_thread(connection, tenant, screening)
            if not thread or thread["information_prepared"] or not can_send(thread):
                return
            resume = connection.execute(
                """SELECT r.extracted_data FROM frontdesk.resume_revisions r
                   JOIN frontdesk.email_messages m ON m.tenant_id=r.tenant_id
                   WHERE r.tenant_id=%s AND r.id=%s AND m.id=%s AND m.thread_id=%s
                     AND m.kind='invite' AND m.delivery_status='queued'""",
                (tenant, thread["resume_revision_id"], message, thread["email_thread_id"]),
            ).fetchone()
        if not resume:
            return
        fields = [
            field for field in thread["information_pending"] if field not in {"phone", "full_name"}
        ]
        source = "\n".join(page["text"] for page in resume["extracted_data"].get("pages", []))
        supplied = resume["extracted_data"].get("candidate_note_answers", {})
        # The application message contains the candidate's current, evidence-verified preferences.
        answers = {field: supplied[field] for field in fields if field in supplied}
        remaining = [field for field in fields if field not in answers]
        answers.update(extract_answers(sarvam, remaining, scrub(source, facts_for(resume))))
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            current = candidate_thread(connection, tenant, screening)
            if current and not current["information_prepared"] and can_send(current):
                save_answers(connection, tenant, current, answers)

    def settle(self, tenant: UUID, message: UUID, status: str, code: str | None = None) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status=%s,provider_error_code=%s
                   WHERE tenant_id=%s AND id=%s AND delivery_status<>'sent'""",
                (status, code, tenant, message),
            )

    def unsent(self, tenant: UUID, message: UUID, error: ProviderError) -> None:
        if error.code in {REJECTED, AUTH_UNCONFIRMED}:
            # Nothing reached the mailbox, so the job retry sends again instead of reconciling.
            self.settle(tenant, message, "queued", error.code)
        else:
            self.settle(tenant, message, "unknown", "DELIVERY_UNCONFIRMED")

    def mailbox_lost(self, tenant: UUID, message: UUID, mailbox: Row, *, sent: bool) -> None:
        """Ask HR to reconnect; the email waits and goes out from the reconnected inbox."""
        if not sent:
            self.settle(tenant, message, "queued", "MAILBOX_RECONNECT")
        with self.database.transaction() as connection:
            mailbox_health.require_reconnect(
                connection, tenant, mailbox["mailbox_id"], mailbox["composio_connected_account_id"]
            )
        raise MailDeferred(MAIL_MODE_RETRY_SECONDS)

    def send_outcome(self, tenant: UUID, application: UUID, message: UUID) -> None:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            record = connection.execute(
                """SELECT m.*,t.provider_thread_id,c.email,c.email_opt_out_at,a.stage,
                          b.status AS mailbox_status,b.provider,b.mailbox_address,
                          b.composio_connected_account_id,b.composio_user_id,b.shared
                   FROM frontdesk.email_messages m
                   JOIN frontdesk.email_threads t ON (t.tenant_id,t.id)=(m.tenant_id,m.thread_id)
                   JOIN frontdesk.mailbox_connections b
                     ON (b.tenant_id,b.id)=(m.tenant_id,m.mailbox_id)
                   JOIN frontdesk.applications a ON a.tenant_id=m.tenant_id AND a.id=%s
                   JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,a.candidate_id)
                   WHERE m.tenant_id=%s AND m.id=%s AND m.template_data->>'application_id'=%s::text
                     AND t.candidate_id=a.candidate_id AND m.direction='outbound'
                   FOR UPDATE OF m""",
                (application, tenant, message, application),
            ).fetchone()
            if not record or record["delivery_status"] in {"sent", "failed"}:
                return
            simulated = record["composio_connected_account_id"].startswith("fake:")
            if record["mailbox_status"] != "active" or (
                self.settings.composio_mode == "fake" and not simulated
            ):
                raise MailDeferred(MAIL_MODE_RETRY_SECONDS)
            if (
                record["kind"] == "hr_message"
                and record["provider"] == "outlook"
                and record["in_reply_to"]
            ):
                parent = connection.execute(
                    """SELECT provider_message_id FROM frontdesk.email_messages
                    WHERE tenant_id=%s AND thread_id=%s AND mailbox_id=%s AND internet_message_id=%s
                    AND provider_message_id IS NOT NULL LIMIT 1""",
                    (tenant, record["thread_id"], record["mailbox_id"], record["in_reply_to"]),
                ).fetchone()
                record["provider_parent_id"] = parent and parent["provider_message_id"]
            expected_stage = "interview" if record["kind"] == "human_interview" else "rejected"
            reconcile = record["delivery_status"] in {"sending", "unknown"}
            if not reconcile and (
                (record["kind"] != "hr_message" and record["stage"] != expected_stage)
                or record["email"] != record["to_address"]
                or record["email_opt_out_at"]
                or (self.settings.composio_mode == "live" and simulated)
            ):
                connection.execute(
                    """UPDATE frontdesk.email_messages SET delivery_status='failed',
                              provider_error_code='APPLICATION_NOT_ELIGIBLE'
                       WHERE tenant_id=%s AND id=%s""",
                    (tenant, message),
                )
                return
            if not reconcile and not simulated:
                lock(connection, f"ats-mailbox:{record['mailbox_address'].casefold()}")
                count = connection.execute(
                    """SELECT count(sent_at) AS total,
                              coalesce(max(sent_at)>now()-interval '1 minute',false) AS too_recent,
                              coalesce(bool_or(delivery_status='sending'),false) AS in_flight
                       FROM frontdesk.email_messages m
                       JOIN frontdesk.mailbox_connections c
                         ON (c.tenant_id,c.id)=(m.tenant_id,m.mailbox_id)
                       WHERE lower(from_address)=%s AND direction='outbound'
                         AND NOT starts_with(c.composio_connected_account_id,'fake:')
                         AND (delivery_status='sending' OR
                              (delivery_status='sent' AND sent_at>now()-interval '24 hours'))""",
                    (record["mailbox_address"].casefold(),),
                ).fetchone()
                if count and count["total"] >= DAILY_SCREENING_EMAILS:
                    raise MailDeferred(3600)
                if count and (count["too_recent"] or count["in_flight"]):
                    raise MailDeferred(60)
            connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status='sending'
                   WHERE tenant_id=%s AND id=%s""",
                (tenant, message),
            )
            if record["provider"] == "outlook" and record["in_reply_to"]:
                parent = connection.execute(
                    """SELECT provider_message_id FROM frontdesk.email_messages
                       WHERE tenant_id=%s AND thread_id=%s AND mailbox_id=%s
                         AND internet_message_id=%s AND provider_message_id IS NOT NULL
                       ORDER BY created_at DESC LIMIT 1""",
                    (tenant, record["thread_id"], record["mailbox_id"], record["in_reply_to"]),
                ).fetchone()
                record["provider_parent_id"] = parent and parent["provider_message_id"]
        adapter = mailer(self.settings)
        try:
            result = (
                adapter.reconcile(record, record)
                if reconcile
                else adapter.send(record, record, record["body_text"])
            )
        except AppError as error:
            if error.code == "MAILBOX_RECONNECT":
                self.mailbox_lost(tenant, message, record, sent=reconcile)
            self.settle(tenant, message, "failed", error.code)
            return
        except ProviderError as error:
            self.unsent(tenant, message, error)
            raise
        if not result or not result.get("id") or not result.get("threadId"):
            self.settle(tenant, message, "unknown", "DELIVERY_UNCONFIRMED")
            raise ProviderError("DELIVERY_UNCONFIRMED", retryable=True)
        with self.database.transaction() as connection:
            connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status='sent',sent_at=now(),
                       provider_message_id=%s,internet_message_id=coalesce(%s,internet_message_id),
                       provider_error_code=NULL WHERE tenant_id=%s AND id=%s""",
                (result["id"], result.get("internetMessageId"), tenant, message),
            )
            connection.execute(
                """UPDATE frontdesk.email_threads SET provider_thread_id=%s,last_message_at=now()
                   WHERE tenant_id=%s AND id=%s
                     AND (provider_thread_id LIKE 'pending:%%' OR provider_thread_id=%s)""",
                (result["threadId"], tenant, record["thread_id"], result["threadId"]),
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
            if thread["mailbox_status"] in {"disconnected", "reconnect_required"}:
                raise MailDeferred(MAIL_MODE_RETRY_SECONDS)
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
            kind = record["kind"]
            flagged = kind.startswith("flagged:")
            eligible = can_send(thread, flagged=flagged)
            if kind.startswith("call_interrupted:"):
                eligible = (
                    can_send(thread, flagged=True)
                    and thread["status"] == "needs_recruiter"
                    and thread["handoff_reason"] == "other"
                    and not connection.execute(
                        """SELECT 1 FROM frontdesk.screenings
                           WHERE tenant_id=%s AND application_id=%s AND created_at>%s""",
                        (tenant, thread["application_id"], thread["created_at"]),
                    ).fetchone()
                )
            if kind.startswith("review_ack:"):
                eligible = (
                    thread["status"] in {"completed", "needs_recruiter"}
                    and not connection.execute(
                        """SELECT 1 FROM frontdesk.screenings
                        WHERE tenant_id=%s AND application_id=%s AND created_at>%s""",
                        (tenant, thread["application_id"], thread["created_at"]),
                    ).fetchone()
                    and not thread["email_opt_out_at"]
                    and thread["application_stage"] in {"screened", "shortlisted", "screening"}
                    and not thread["automation_paused_at"]
                    and thread["mailbox_status"] == "active"
                    and thread["opening_status"] == "open"
                )
            if (
                kind.startswith("review_ack:")
                and connection.execute(
                    """SELECT 1 FROM frontdesk.call_attempts
                   WHERE tenant_id=%s AND screening_id=%s
                   AND status IN ('queued','dial_unknown','ringing','active')""",
                    (tenant, screening),
                ).fetchone()
            ):
                raise MailDeferred(60)
            if (
                kind.startswith("review_ack:")
                and connection.execute(
                    """SELECT 1 FROM frontdesk.email_messages WHERE tenant_id=%s AND thread_id=%s
                  AND kind='hr_message' AND created_at>%s AND delivery_status<>'failed'""",
                    (tenant, thread["email_thread_id"], record["created_at"]),
                ).fetchone()
            ):
                eligible = False
            if (
                kind.startswith("phone_change:")
                and not connection.execute(
                    """SELECT 1 FROM frontdesk.candidates WHERE tenant_id=%s AND id=%s
                   AND pending_phone IS NOT NULL""",
                    (tenant, thread["candidate_id"]),
                ).fetchone()
            ):
                eligible = False
            reconcile = record["delivery_status"] in {"sending", "unknown"}
            if not reconcile and kind.partition(":")[0] in FOLLOW_UPS:
                eligible = eligible and follow_up_allowed(connection, tenant, thread, kind)
            if not eligible or thread["email"] != record["to_address"]:
                connection.execute(
                    """UPDATE frontdesk.email_messages SET delivery_status='failed',
                              provider_error_code='SCREENING_NOT_ELIGIBLE'
                       WHERE tenant_id=%s AND id=%s""",
                    (tenant, message),
                )
                return
            booking_email = kind in BOOKING_EMAILS or kind.startswith(BOOKING_EMAIL_PREFIXES)
            if not reconcile and kind.startswith(("reminder:", "confirmation:")):
                active_booking = connection.execute(
                    """SELECT 1 FROM frontdesk.screening_bookings
                       WHERE tenant_id=%s AND screening_id=%s AND id::text=%s AND status='booked'
                         AND consent_withdrawn_at IS NULL AND starts_at>now()""",
                    (tenant, screening, kind.split(":", 1)[1]),
                ).fetchone()
                if not active_booking:
                    connection.execute(
                        """UPDATE frontdesk.email_messages SET delivery_status='failed',
                                  provider_error_code='BOOKING_SUPERSEDED'
                           WHERE tenant_id=%s AND id=%s""",
                        (tenant, message),
                    )
                    return
            detail_reply = kind.startswith("reply_details:")
            ask_for_details = bool(
                thread["information_pending"] and (booking_email or detail_reply)
            )
            if not reconcile and (
                thread["automation_paused_at"]
                or (booking_email and not ask_for_details and not thread["question_set_id"])
            ):
                raise MailDeferred(MAIL_MODE_RETRY_SECONDS)
            if (
                not reconcile
                and not flagged
                and not thread["information_prepared"]
                and not kind.startswith("review_ack:")
            ):
                raise MailDeferred(MAIL_MODE_RETRY_SECONDS)
            if not reconcile and (
                (detail_reply and not ask_for_details)
                or (
                    ask_for_details
                    and not kind.startswith("phone_change:")
                    and thread["follow_up_count"] >= MAX_INFORMATION_FOLLOW_UPS
                )
            ):
                if ask_for_details:
                    open_information_handoff(connection, tenant, screening)
                connection.execute(
                    """UPDATE frontdesk.email_messages SET delivery_status='failed',
                              provider_error_code='FOLLOW_UP_SUPERSEDED'
                       WHERE tenant_id=%s AND id=%s""",
                    (tenant, message),
                )
                return
            if not reconcile and self.settings.composio_mode == "live":
                lock(connection, f"ats-mailbox:{thread['mailbox_address'].casefold()}")
                day_count = connection.execute(
                    """SELECT count(sent_at) AS total,
                             count(sent_at) FILTER (WHERE kind='invite') AS invites,
                             coalesce(max(sent_at)>now()-interval '1 minute',false) AS too_recent,
                             coalesce(bool_or(delivery_status='sending'),false) AS in_flight
                       FROM frontdesk.email_messages m
                       JOIN frontdesk.mailbox_connections c
                         ON (c.tenant_id,c.id)=(m.tenant_id,m.mailbox_id)
                       WHERE lower(from_address)=%s AND direction='outbound'
                         AND NOT starts_with(c.composio_connected_account_id,'fake:')
                         AND (delivery_status='sending' OR
                              (delivery_status='sent' AND sent_at>now()-interval '24 hours'))""",
                    (thread["mailbox_address"].casefold(),),
                ).fetchone()
                local = datetime.now(UTC).astimezone(IST)
                # A missed-call note answers a slot the candidate booked, so it can't wait for
                # office hours.
                transactional = kind.startswith(("confirmation:", "reminder:", "rebook"))
                if not transactional and (local.weekday() >= 5 or not 9 <= local.hour < 19):
                    raise MailDeferred(3600)
                if (
                    not transactional
                    and day_count
                    and (
                        day_count["total"] >= DAILY_SCREENING_EMAILS
                        or record["kind"] == "invite"
                        and day_count["invites"] >= DAILY_INVITES
                    )
                ):
                    raise MailDeferred(3600)
                if day_count and (day_count["too_recent"] or day_count["in_flight"]):
                    raise MailDeferred(60)
            with_link = booking_email and (not ask_for_details or kind.startswith("phone_change:"))
            if not reconcile and issues_token(kind):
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
            if thread.get("provider") == "outlook" and record["kind"] != "invite":
                parent = connection.execute(
                    """SELECT provider_message_id FROM frontdesk.email_messages
                       WHERE tenant_id=%s AND thread_id=%s AND id<>%s
                         AND delivery_status IN ('received','sent')
                         AND provider_message_id IS NOT NULL
                       ORDER BY (internet_message_id=%s) DESC NULLS LAST,created_at DESC LIMIT 1""",
                    (tenant, thread["email_thread_id"], message, record["in_reply_to"]),
                ).fetchone()
                record["provider_parent_id"] = parent and parent["provider_message_id"]
            body = record["body_text"]
            if ask_for_details and not reconcile and not kind.startswith("phone_change:"):
                if kind == "invite":
                    body = (
                        "Hello,\n\nThank you for your application. We’d like to invite you "
                        "to a phone screening with our AI interviewer."
                    )
                elif not detail_reply:
                    body = ""
                body = "\n\n".join(
                    filter(None, (body, request_body(thread["information_pending"])))
                )
            connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status='sending',body_text=%s
                   WHERE tenant_id=%s AND id=%s""",
                (body, tenant, message),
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
            if with_link:
                body += "\n\n" + booking_url(self.settings, thread)
            try:
                result = adapter.send(
                    thread, {**record, "provider_thread_id": thread["provider_thread_id"]}, body
                )
            except AppError as error:
                if error.code == "MAILBOX_RECONNECT":
                    self.mailbox_lost(tenant, message, thread, sent=False)
                self.settle(tenant, message, "failed", error.code)
                return
            except ProviderError as error:
                self.unsent(tenant, message, error)
                raise
        if not result.get("id") or not result.get("threadId"):
            self.settle(tenant, message, "unknown", "DELIVERY_UNCONFIRMED")
            raise ProviderError("DELIVERY_UNCONFIRMED", retryable=True)
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            recorded = connection.execute(
                """UPDATE frontdesk.email_messages SET delivery_status='sent',sent_at=now(),
                          provider_message_id=%s,
                          internet_message_id=coalesce(%s,internet_message_id),provider_error_code=NULL
                   WHERE tenant_id=%s AND id=%s AND delivery_status<>'sent'""",
                (result["id"], result.get("internetMessageId"), tenant, message),
            )
            if recorded.rowcount == 0:
                return
            connection.execute(
                """UPDATE frontdesk.email_threads SET provider_thread_id=%s,last_message_at=now()
                   WHERE tenant_id=%s AND id=%s
                     AND (provider_thread_id LIKE 'pending:%%' OR provider_thread_id=%s)""",
                (result["threadId"], tenant, thread["email_thread_id"], result["threadId"]),
            )
            if ask_for_details and kind != "invite":
                connection.execute(
                    """UPDATE frontdesk.screenings SET follow_up_count=follow_up_count+1
                       WHERE tenant_id=%s AND id=%s AND follow_up_count<%s""",
                    (tenant, screening, MAX_INFORMATION_FOLLOW_UPS),
                )
            if with_link and issues_token(kind):
                schedule_expiry(connection, tenant, screening, thread["booking_token_expires_at"])
            timers: tuple[tuple[str, int], ...] = (
                ("followup1", 24),
                ("followup2", 48),
            )
            if kind.startswith("details_complete:"):
                timers = tuple((f"{name}:{message}", hours) for name, hours in timers)
            if kind == "invite" or kind.startswith("details_complete:"):
                for timer_kind, hours in timers:
                    enqueue(
                        connection,
                        tenant,
                        "screening_follow_up",
                        f"{timer_kind}:{screening}",
                        {
                            "action": "screening_timer",
                            "screening": str(screening),
                            "kind": timer_kind,
                        },
                    )
                    connection.execute(
                        """UPDATE frontdesk.workflow_jobs SET run_at=now()+%s * interval '1 hour'
                           WHERE tenant_id=%s AND dedupe_key=%s AND status='queued'""",
                        (hours, tenant, f"phase2:{timer_kind}:{screening}"),
                    )

    def timer(self, tenant: UUID, screening: UUID, kind: str) -> None:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            thread = candidate_thread(connection, tenant, screening)
            if thread and thread["automation_paused_at"]:
                raise MailDeferred(MAIL_MODE_RETRY_SECONDS)
            if (
                kind.startswith("call_interrupted:")
                and thread
                and thread["status"] == "needs_recruiter"
                and thread["handoff_reason"] == "other"
                and can_send(thread, flagged=True)
            ):
                attempts = connection.execute(
                    """SELECT count(*) AS total FROM frontdesk.call_attempts
                       WHERE tenant_id=%s AND screening_id=%s AND booking_id=%s
                         AND status='ended'
                         AND (provider_request_id IS NOT NULL OR answered_at IS NOT NULL)
                       HAVING bool_or(outcome='disconnected' AND answered_at IS NOT NULL)""",
                    (tenant, screening, UUID(kind.split(":", 1)[1])),
                ).fetchone()
                if not attempts or not attempts["total"]:
                    return
                count = attempts["total"]
                calls = "one call attempt" if count == 1 else f"{count} call attempts"
                role = thread["settings_snapshot"]["role_title"]
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    kind,
                    f"Hello,\n\nWe’re sorry your phone screening for {role} was interrupted. "
                    f"We couldn’t complete the screening after {calls}. "
                    "No further calls are scheduled.\n\n"
                    "If you’d like to reschedule, please reply to this email with your "
                    "preferred dates, times and time zone. Our recruiting team will review "
                    "your request and get back to you.\n\n"
                    f"Best regards,\n{thread['settings_snapshot']['company']} recruiting team",
                    subject=f"Your interrupted screening for {role} — next steps",
                )
                return
            if (
                (kind == "call_missed" or kind.startswith("call_missed:"))
                and thread
                and thread["status"] == "awaiting_rebooking"
            ):
                if not can_send(thread):
                    return
                rebook_kind = "rebook:" + kind.split(":", 1)[-1] if ":" in kind else "rebook"
                if ":" in kind:
                    booking = connection.execute(
                        """SELECT id,status FROM frontdesk.screening_bookings
                           WHERE tenant_id=%s AND screening_id=%s ORDER BY booked_at DESC,id DESC
                           LIMIT 1""",
                        (tenant, screening),
                    ).fetchone()
                    if (
                        not booking
                        or booking["status"] != "no_answer"
                        or str(booking["id"]) != kind.split(":", 1)[1]
                    ):
                        return
                if connection.execute(
                    """SELECT 1 FROM frontdesk.email_messages WHERE tenant_id=%s AND thread_id=%s
                       AND direction='outbound' AND kind=%s""",
                    (tenant, thread["email_thread_id"], rebook_kind),
                ).fetchone():
                    return
                dialled = (
                    connection.execute(
                        """SELECT to_phone_e164,outcome,coalesce(dialed_at,ended_at) AS called_at
                           FROM frontdesk.call_attempts
                           WHERE tenant_id=%s AND screening_id=%s AND booking_id=%s
                             AND status='ended'
                           ORDER BY called_at,id""",
                        (tenant, screening, UUID(kind.split(":", 1)[1])),
                    ).fetchall()
                    if ":" in kind
                    else []
                )
                expiry = datetime.now(UTC) + INVITE_LIFETIME
                token = booking_token(secret(self.settings), screening, expiry)
                connection.execute(
                    """UPDATE frontdesk.screenings SET booking_token_hash=%s,
                              booking_token_expires_at=%s,finalized_at=NULL,updated_at=now()
                       WHERE tenant_id=%s AND id=%s AND status='awaiting_rebooking'""",
                    (token_hash(token), expiry, tenant, screening),
                )
                schedule_expiry(connection, tenant, screening, expiry)
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    rebook_kind,
                    missed_call_body(dialled),
                    subject=missed_call_subject(dialled, thread["settings_snapshot"]["role_title"]),
                )
                return
            if kind == "invite_expiry" or kind.startswith("invite_expiry:"):
                if not thread or thread["status"] not in EXPIRABLE:
                    return
                expires = thread["booking_token_expires_at"]
                if expires is None:
                    return
                if expires > datetime.now(UTC):
                    # The link was reissued after this timer was set, so wait for the new expiry.
                    raise MailDeferred(ceil((expires - datetime.now(UTC)).total_seconds()))
                connection.execute(
                    """UPDATE frontdesk.screenings SET status='expired',updated_at=now()
                       WHERE tenant_id=%s AND id=%s AND status=ANY(%s)
                         AND booking_token_expires_at<=%s""",
                    (tenant, screening, list(EXPIRABLE), datetime.now(UTC)),
                )
                return
            if not thread or thread["status"] != "invited":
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
            elif kind.partition(":")[0] in FOLLOW_UPS and follow_up_allowed(
                connection, tenant, thread, kind
            ):
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    kind,
                    (
                        "Hello,\n\nWe’re following up on your screening invitation. "
                        "Please use the link below to choose a time for your phone call. "
                        "If you need help booking, reply to this email."
                    ),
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
                config = thread["settings_snapshot"]
                role = config["role_title"]
                company = config["company"]
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    f"reminder:{booking}",
                    f"Hello {config['candidate_name']},\n\n"
                    f"Your AI phone screening for {role} at {company} starts soon.\n\n"
                    f"Confirmed time: {label}\n\n"
                    "We’ll call the number you confirmed when booking. Please keep your phone "
                    "nearby and find a quiet place with good reception.\n\n"
                    "You don’t need to confirm again. If you need to change the time, "
                    "please reply to this email.\n\n"
                    f"Best regards,\n{company} recruiting team",
                    subject=f"Screening reminder: {role} at {company} · {label}",
                )
