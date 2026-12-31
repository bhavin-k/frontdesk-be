"""Run the guarded candidate reply workflow using durable LangGraph checkpoints."""

from base64 import urlsafe_b64decode
from datetime import date, datetime, time
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from typing import Literal, TypedDict
from uuid import UUID, uuid4

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import Field

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.core.config import Settings
from recruitment.core.errors import ProviderError
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.document_processing.schemas.documents import Contract
from recruitment.modules.document_processing.services.processor import prompt
from recruitment.modules.email.adapters.composio import ComposioMailbox, mailer
from recruitment.modules.email.adapters.outlook import read_reply
from recruitment.modules.screening.schemas.information import InformationField
from recruitment.modules.screening.services.booking_tokens import IST
from recruitment.modules.screening.services.conversation_context import (
    ConversationMemory,
    message_context,
    recent_history,
    summarize_history,
)
from recruitment.modules.screening.services.information import (
    MAX_INFORMATION_FOLLOW_UPS,
    authored_reply,
    extract_answers,
    open_information_handoff,
    save_answers,
)
from recruitment.modules.screening.services.outreach import (
    candidate_thread,
    enqueue_message,
)

type Intent = Literal[
    "booking",
    "reschedule",
    "not_interested",
    "opt_out",
    "out_of_office",
    "question",
    "human",
    "details",
    "irrelevant",
    "manipulation",
    "confirmation",
]
MAX_IRRELEVANT_REPLIES = 3
MAX_REPLY_CHARS = 12000
MAX_RAW_MESSAGE = 2 * 1024 * 1024
MAX_JOB_CONTEXT = 12000


class ReplyDecision(Contract):
    intent: Intent
    job_quote: str | None = Field(default=None, min_length=12, max_length=300)
    return_on: date | None = None


class ReplyState(TypedDict, total=False):
    allowed: bool
    intent: Intent
    job_quote: str | None
    return_on: str | None
    awaiting_details: bool
    memory: ConversationMemory


def record_screening_reply(
    database: SharedDatabase,
    settings: Settings,
    tenant: UUID,
    mailbox: UUID,
    provider_id: str,
    *,
    remote: Row | None = None,
) -> tuple[UUID, UUID] | None:
    with database.transaction() as connection:
        account = connection.execute(
            """SELECT * FROM frontdesk.mailbox_connections
               WHERE tenant_id=%s AND id=%s AND status='active'""",
            (tenant, mailbox),
        ).fetchone()
    if not account:
        return None
    adapter = mailer(settings)
    if remote is None:
        remote = (
            read_reply(adapter, account, provider_id)
            if account["provider"] == "outlook"
            else read_gmail_reply(adapter, account, provider_id)
        )
    if not remote or not remote.get("threadId") or not remote.get("sender"):
        return None
    provider_id = remote["id"] or provider_id
    sender = remote["sender"].casefold()
    with database.transaction() as connection:
        lock(connection, f"phase2-tenant:{tenant}")
        screening = connection.execute(
            """SELECT s.id,s.email_thread_id,s.status FROM frontdesk.screenings s
               JOIN frontdesk.email_threads t ON (t.tenant_id,t.id)=(s.tenant_id,s.email_thread_id)
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
               WHERE s.tenant_id=%s AND t.mailbox_id=%s AND t.provider_thread_id=%s
                 AND lower(c.email)=%s
               ORDER BY s.created_at DESC LIMIT 1""",
            (tenant, mailbox, remote["threadId"], sender),
        ).fetchone()
        direct = screening is None
        if direct and not remote.get("has_attachments"):
            matches = connection.execute(
                """SELECT s.id,s.email_thread_id,s.status
                   FROM frontdesk.screenings s
                   JOIN frontdesk.email_threads t
                     ON (t.tenant_id,t.id)=(s.tenant_id,s.email_thread_id)
                   JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
                   JOIN frontdesk.applications a
                     ON (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
                   WHERE s.tenant_id=%s AND t.mailbox_id=%s AND lower(c.email)=%s
                     AND s.status IN
                         ('invited','booked','awaiting_rebooking','in_progress','needs_recruiter','completed')
                     AND a.stage IN ('shortlisted','screening','screened')
                     AND NOT EXISTS (SELECT 1 FROM frontdesk.email_threads existing
                         WHERE existing.tenant_id=s.tenant_id AND existing.mailbox_id=t.mailbox_id
                           AND existing.provider_thread_id=%s) LIMIT 2""",
                (tenant, mailbox, sender, remote["threadId"]),
            ).fetchall()
            if len(matches) == 1:
                screening = matches[0]
        if not screening:
            return None
        record = connection.execute(
            """INSERT INTO frontdesk.email_messages (
                   tenant_id,id,thread_id,mailbox_id,direction,kind,provider_message_id,
                   internet_message_id,from_address,to_address,subject,body_text,
                   delivery_status,received_at,template_data
               ) VALUES (%s,%s,%s,%s,'inbound',%s,%s,%s,%s,%s,%s,%s,'received',
                         coalesce(%s::timestamptz,now()),%s)
               ON CONFLICT (tenant_id,mailbox_id,provider_message_id) DO NOTHING RETURNING id""",
            (
                tenant,
                uuid4(),
                screening["email_thread_id"],
                mailbox,
                "reply:in_call" if screening["status"] == "in_progress" else "candidate_reply",
                provider_id,
                (remote.get("internetMessageId") or "")[:250],
                sender,
                account["mailbox_address"],
                remote["subject"][:250],
                remote["content"][:MAX_REPLY_CHARS],
                remote.get("received_at"),
                Jsonb({"direct": direct}),
            ),
        ).fetchone()
        if not record:
            record = connection.execute(
                """SELECT id FROM frontdesk.email_messages
                   WHERE tenant_id=%s AND mailbox_id=%s AND provider_message_id=%s AND thread_id=%s
                     AND (kind='candidate_reply' OR kind LIKE 'reply:%%')""",
                (tenant, mailbox, provider_id, screening["email_thread_id"]),
            ).fetchone()
    return (screening["id"], record["id"]) if record else None


def read_gmail_reply(adapter: ComposioMailbox, account: Row, provider_id: str) -> Row | None:
    remote = adapter.gmail(account, "GET", f"/messages/{provider_id}?format=raw")
    raw = remote.get("raw")
    if not isinstance(raw, str) or len(raw) > MAX_RAW_MESSAGE or not remote.get("threadId"):
        return None
    email = BytesParser(policy=policy.default).parsebytes(
        urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    )
    sender = parseaddr(str(email.get("From", "")))[1].casefold()
    recipients = {address.casefold() for _, address in getaddresses(email.get_all("To", []))}
    if account["mailbox_address"] not in recipients:
        return None
    body = email.get_body(preferencelist=("plain",))
    content = body.get_content() if body else remote.get("snippet", "")
    if not isinstance(content, str):
        return None
    return {
        "id": provider_id,
        "threadId": remote["threadId"],
        "internetMessageId": str(email.get("Message-ID", "")),
        "sender": sender,
        "subject": str(email.get("Subject", "")),
        "content": content,
    }


def handle_reply(
    database: SharedDatabase,
    sarvam: SarvamDocuments,
    tenant: UUID,
    screening: UUID,
    message: UUID,
) -> None:
    def review_context(thread: Row) -> bool:
        return bool(
            (
                thread["status"] == "completed"
                or thread["status"] == "needs_recruiter"
                and thread["disconnected"]
            )
            and thread["application_stage"] in {"screening", "screened", "shortlisted"}
            and not thread["email_opt_out_at"]
            and not thread["automation_paused_at"]
            and thread["opening_status"] == "open"
            and thread["mailbox_status"] == "active"
        )

    def guarded_reply() -> Row | None:
        with database.transaction() as connection:
            thread = candidate_thread(connection, tenant, screening)
            if not thread or not (reply_allowed(thread) or review_context(thread)):
                return None
            return connection.execute(
                """SELECT m.body_text,j.description_text,m.thread_id,m.mailbox_id,m.created_at,
                          %s::text[] AS information_pending,%s::jsonb AS information_answers,
                          %s::text AS screening_status
                   FROM frontdesk.email_messages m
                   JOIN frontdesk.job_revisions j ON j.tenant_id=m.tenant_id AND j.id=%s
                   WHERE m.tenant_id=%s AND m.id=%s AND m.thread_id=%s AND m.mailbox_id=%s
                     AND lower(m.from_address)=%s AND m.kind='candidate_reply'""",
                (
                    thread["information_pending"],
                    Jsonb(thread["information_answers"] or {}),
                    thread["status"],
                    thread["job_revision_id"],
                    tenant,
                    message,
                    thread["email_thread_id"],
                    thread["mailbox_id"],
                    thread["email"].casefold(),
                ),
            ).fetchone()

    def guard(state: ReplyState) -> ReplyState:
        return {"allowed": guarded_reply() is not None}

    def summarize_context(state: ReplyState) -> ReplyState:
        reply = guarded_reply()
        if not reply:
            return {}
        history = recent_history(database, tenant, message, reply)
        return {
            "memory": summarize_history(
                database, sarvam, tenant, reply, history, state.get("memory")
            )
        }

    def classify(state: ReplyState) -> ReplyState:
        reply = guarded_reply()
        if not reply:
            return {
                "intent": "human",
                "job_quote": None,
                "return_on": None,
                "awaiting_details": False,
            }
        history = recent_history(database, tenant, message, reply)
        memory = state.get("memory")
        output = sarvam.generate(
            ReplyDecision,
            prompt("ats-screening-reply-v1.txt"),
            [
                data_part(
                    {
                        "conversation_summary": memory["summary"] if memory else "",
                        "thread": message_context(list(reversed(history))),
                        "published_job": (reply["description_text"] or "")[:MAX_JOB_CONTEXT],
                        "requested_fields": reply["information_pending"],
                        "collected_fields": reply["information_answers"],
                        "booking_status": reply["screening_status"],
                        "reply": authored_reply(reply["body_text"]),
                    }
                )
            ],
            max_tokens=2048,
        )
        return {
            "intent": output.intent,
            "job_quote": output.job_quote,
            "return_on": output.return_on.isoformat() if output.return_on else None,
            "awaiting_details": bool(reply["information_pending"])
            and reply["screening_status"] not in {"completed", "needs_recruiter"},
        }

    def apply_reply(state: ReplyState, answers: dict[InformationField, str]) -> ReplyState:
        intent = state.get("intent", "human")
        quote = state.get("job_quote")
        with database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            thread = candidate_thread(connection, tenant, screening)
            if not thread or not (reply_allowed(thread) or review_context(thread)):
                return {}
            if intent == "question":
                job = connection.execute(
                    """SELECT description_text FROM frontdesk.job_revisions
                       WHERE tenant_id=%s AND id=%s""",
                    (tenant, thread["job_revision_id"]),
                ).fetchone()
                if not job or not quote or quote not in (job["description_text"] or ""):
                    intent = "human"
            receipt = connection.execute(
                """UPDATE frontdesk.email_messages SET kind=%s
                   WHERE tenant_id=%s AND id=%s AND thread_id=%s AND mailbox_id=%s
                     AND lower(from_address)=%s AND kind='candidate_reply'
                   RETURNING CASE WHEN template_data->>'direct'='true' THEN NULL
                                  ELSE internet_message_id END AS internet_message_id,
                             template_data->>'direct'='true' AS direct""",
                (
                    f"reply:{intent}",
                    tenant,
                    message,
                    thread["email_thread_id"],
                    thread["mailbox_id"],
                    thread["email"].casefold(),
                ),
            ).fetchone()
            if not receipt:
                return {}
            if receipt["direct"] and intent in {"not_interested", "opt_out"}:
                # Matched by From address alone, which anyone can forge, so HR confirms it.
                connection.execute(
                    """INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id,action,
                                                     screening_id)
                       VALUES (%s,'Candidate may have withdrawn · confirm',%s,%s,%s)""",
                    (
                        tenant,
                        thread["application_id"],
                        "confirm_opt_out" if intent == "opt_out" else "confirm_withdrawal",
                        screening,
                    ),
                )
                return {}
            if intent in {"irrelevant", "manipulation"}:
                connection.execute(
                    """INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id)
                    VALUES (%s,'Flagged email · automation skipped',%s)""",
                    (tenant, thread["application_id"]),
                )
                if review_context(thread):
                    return {}
            if review_context(thread) and intent in {"not_interested", "opt_out"}:
                connection.execute(
                    """INSERT INTO
                  frontdesk.hr_alerts(tenant_id,label,application_id)
                    VALUES (%s,'Candidate declined contact',%s)""",
                    (tenant, thread["application_id"]),
                )
                if intent == "opt_out":
                    connection.execute(
                        """UPDATE frontdesk.candidates SET email_opt_out_at=now()
                      WHERE tenant_id=%s AND id=%s""",
                        (tenant, thread["candidate_id"]),
                    )
                return {}
            if review_context(thread):
                if intent in {"reschedule", "booking", "human", "question"}:
                    connection.execute(
                        """UPDATE frontdesk.email_messages SET kind='reply:review'
                        WHERE tenant_id=%s AND id=%s""",
                        (tenant, message),
                    )
                    connection.execute(
                        """INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id)
                        VALUES (%s,'Screening request needs HR review',%s)""",
                        (tenant, thread["application_id"]),
                    )
                    enqueue_message(
                        connection,
                        tenant,
                        thread,
                        f"review_ack:{screening}",
                        "Thanks for getting in touch. Our hiring team is reviewing your request. "
                        "We will email you when we have an update.",
                        parent=receipt["internet_message_id"],
                    )
                return {}
            if intent in {"irrelevant", "manipulation"}:
                count = connection.execute(
                    """SELECT count(*) AS total FROM frontdesk.email_messages
                       WHERE tenant_id=%s AND thread_id=%s AND direction='inbound'
                         AND kind IN ('reply:irrelevant','reply:manipulation')""",
                    (tenant, thread["email_thread_id"]),
                ).fetchone()
                if count and count["total"] >= MAX_IRRELEVANT_REPLIES:
                    enqueue_message(
                        connection,
                        tenant,
                        thread,
                        f"flagged:{screening}",
                        "We have paused automated recruitment follow-up because several replies "
                        "were unrelated to this hiring process or attempted to interfere with it. "
                        "Your application will be reviewed by the recruitment team.",
                        parent=receipt["internet_message_id"],
                    )
                    connection.execute(
                        """UPDATE frontdesk.screenings SET status='needs_recruiter',
                                  handoff_reason='other',handoff_status='open',updated_at=now()
                           WHERE tenant_id=%s AND id=%s""",
                        (tenant, screening),
                    )
                    connection.execute(
                        """UPDATE frontdesk.screening_bookings
                           SET status='cancelled',cancelled_at=now()
                           WHERE tenant_id=%s AND screening_id=%s AND status='booked'""",
                        (tenant, screening),
                    )
                    connection.execute(
                        """UPDATE frontdesk.call_attempts SET status='cancelled'
                           WHERE tenant_id=%s AND screening_id=%s AND status='queued'""",
                        (tenant, screening),
                    )
                return {}
            if intent == "confirmation":
                return {}
            if intent in {"booking", "reschedule", "question", "details"}:
                connection.execute(
                    """UPDATE frontdesk.candidates SET email_verified_at=now()
                       WHERE tenant_id=%s AND id=%s AND email_verified_at IS NULL""",
                    (tenant, thread["candidate_id"]),
                )
            if intent in {"not_interested", "opt_out"}:
                withdraw_application(connection, tenant, thread, opt_out=intent == "opt_out")
            elif thread["information_pending"] and intent in {
                "booking",
                "reschedule",
                "question",
                "details",
            }:
                if answers and not save_answers(connection, tenant, thread, answers):
                    open_information_handoff(connection, tenant, screening)
                    return {}
                citation = (
                    f"From the published job description: “{quote}”" if intent == "question" else ""
                )
                if not thread["information_pending"]:
                    enqueue_message(
                        connection,
                        tenant,
                        thread,
                        f"details_complete:{message}",
                        "\n\n".join(
                            filter(None, (citation, "Thank you. Choose a time for your screening."))
                        ),
                        parent=receipt["internet_message_id"],
                    )
                elif thread["follow_up_count"] < MAX_INFORMATION_FOLLOW_UPS:
                    enqueue_message(
                        connection,
                        tenant,
                        thread,
                        f"reply_details:{message}",
                        citation,
                        parent=receipt["internet_message_id"],
                    )
                else:
                    open_information_handoff(connection, tenant, screening)
            elif intent in {"booking", "reschedule", "question"}:
                content = "Choose or change your screening time at the link below."
                if intent == "question":
                    content = f"From the published job description: “{quote}”\n\n{content}"
                enqueue_message(
                    connection,
                    tenant,
                    thread,
                    ("reply_reschedule:" if intent == "reschedule" else "reply_booking:")
                    + str(message),
                    content,
                    parent=receipt["internet_message_id"],
                )
            elif intent == "out_of_office" and schedule_return(
                connection, tenant, thread, message, state.get("return_on")
            ):
                return {}
            elif intent in {"human", "out_of_office"}:
                connection.execute(
                    """UPDATE frontdesk.screenings SET handoff_reason='other',handoff_status='open',
                          updated_at=now() WHERE tenant_id=%s AND id=%s""",
                    (tenant, screening),
                )
        return {}

    def apply(state: ReplyState) -> ReplyState:
        return apply_reply(state, {})

    def missing_information(state: ReplyState) -> ReplyState:
        reply = guarded_reply()
        if not reply:
            return {}
        answers = extract_answers(
            sarvam, reply["information_pending"], authored_reply(reply["body_text"])
        )
        return apply_reply(state, answers)

    def after_guard(state: ReplyState) -> Literal["summarize_context", "end"]:
        return "summarize_context" if state.get("allowed") else "end"

    def after_classification(state: ReplyState) -> Literal["missing_information", "apply"]:
        if state.get("awaiting_details") and state.get("intent") in {
            "details",
            "booking",
            "reschedule",
            "question",
        }:
            return "missing_information"
        return "apply"

    graph = StateGraph(ReplyState)
    graph.add_node("guard", guard)
    graph.add_node("summarize_context", summarize_context)
    graph.add_node("classify", classify)
    graph.add_node("missing_information", missing_information)
    graph.add_node("apply", apply)
    graph.add_edge(START, "guard")
    graph.add_conditional_edges(
        "guard", after_guard, {"summarize_context": "summarize_context", "end": END}
    )
    graph.add_edge("summarize_context", "classify")
    graph.add_conditional_edges("classify", after_classification)
    graph.add_edge("missing_information", END)
    graph.add_edge("apply", END)
    if not database.url:
        raise ProviderError("SCREENING_DATABASE_UNAVAILABLE", retryable=True)
    with psycopg.connect(
        database.url.get_secret_value(),
        autocommit=True,
        row_factory=dict_row,
        options="-c search_path=ats_checkpoints,public",
    ) as connection:
        # Serialize checkpoint updates for a screening across email workers.
        connection.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"reply:{tenant}:{screening}",)
        )
        graph.compile(checkpointer=PostgresSaver(connection)).invoke(
            {"allowed": False, "job_quote": None, "return_on": None},
            {"configurable": {"thread_id": f"{tenant}:{screening}"}},
        )


def withdraw_application(
    connection: Connection, tenant: UUID, thread: Row, *, opt_out: bool
) -> None:
    """Withdraw the candidate from a screening that has not yet run, as they asked."""
    if opt_out:
        connection.execute(
            """UPDATE frontdesk.candidates SET email_opt_out_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (tenant, thread["candidate_id"]),
        )
    connection.execute(
        """UPDATE frontdesk.screening_bookings SET status='cancelled',cancelled_at=now()
           WHERE tenant_id=%s AND screening_id=%s AND status='booked'""",
        (tenant, thread["id"]),
    )
    connection.execute(
        """UPDATE frontdesk.screenings SET status='declined',updated_at=now()
           WHERE tenant_id=%s AND id=%s AND status IN ('invited','booked','awaiting_rebooking')""",
        (tenant, thread["id"]),
    )
    connection.execute(
        """UPDATE frontdesk.applications SET stage='withdrawn',updated_at=now()
           WHERE tenant_id=%s AND id=%s AND stage IN ('shortlisted','screening')""",
        (tenant, thread["application_id"]),
    )


def reply_allowed(thread: Row) -> bool:
    return bool(
        thread["email"]
        and not thread["email_opt_out_at"]
        and thread["mailbox_status"] == "active"
        and thread["application_stage"] in {"shortlisted", "screening"}
        and thread["opening_status"] == "open"
        and not thread["automation_paused_at"]
        and thread["handoff_status"] != "open"
        and thread["status"] in {"invited", "booked", "awaiting_rebooking"}
    )


def schedule_return(
    connection: Connection, tenant: UUID, thread: Row, message: UUID, return_on: str | None
) -> bool:
    if not return_on or not thread["booking_token_expires_at"] or thread["status"] != "invited":
        return False
    start = datetime.combine(date.fromisoformat(return_on), time(9), tzinfo=IST)
    if not datetime.now(IST) < start < thread["booking_token_expires_at"]:
        return False
    kind = f"away_resume:{message}"
    enqueue(
        connection,
        tenant,
        "screening_follow_up",
        kind,
        {"action": "screening_timer", "screening": str(thread["id"]), "kind": kind},
    )
    connection.execute(
        """UPDATE frontdesk.workflow_jobs SET run_at=%s WHERE tenant_id=%s AND dedupe_key=%s
           AND status='queued'""",
        (start, tenant, f"phase2:{kind}"),
    )
    return True
