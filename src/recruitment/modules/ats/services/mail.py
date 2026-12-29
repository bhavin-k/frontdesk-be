from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.ats.schemas.pipeline import RecruiterMail
from recruitment.modules.ats.services.pipeline import record_action
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.email.services.outcomes import queue_outcome


class MailState(TypedDict, total=False):
    application: str
    action: str
    status: str


def compose(
    database: SharedDatabase,
    identity: ActorIdentity,
    settings: Settings,
    application: UUID,
    payload: RecruiterMail,
) -> Row:
    tenant = identity.tenant_id
    with database.transaction() as db:
        lock(db, f"ats-application:{tenant}:{application}")
        lock(db, f"phase2-tenant:{tenant}")
        actor = ensure_member(db, identity)
        linked = db.execute(
            """SELECT a.stage,c.email FROM frontdesk.applications a
            JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,a.candidate_id)
            WHERE a.tenant_id=%s AND a.id=%s
             AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now()) FOR UPDATE
               OF a""",
            (tenant, application),
        ).fetchone()
        if not linked or not linked["email"]:
            raise AppError("NO_CANDIDATE", "Check this candidate and their email.", 409)
        if not payload.body.strip() or not payload.subject.strip():
            raise AppError("EMPTY_MAIL", "Enter a subject and message.", 422)
        key = f"application:{application}:{payload.request_id}"
        if db.execute(
            "SELECT 1 FROM frontdesk.email_messages WHERE tenant_id=%s AND send_key=%s",
            (tenant, key),
        ).fetchone():
            return {"status": "already_queued"}

        def confirm(state: MailState) -> MailState:
            decision = payload.decision
            if decision:
                if (
                    decision.action
                    not in {"interview", "reopen_interview", "retake", "reschedule", "reject"}
                    or decision.request_id != payload.request_id
                ):
                    raise AppError("INVALID_ACTION", "Check the selected action.", 422)
                if not decision.reason.strip():
                    raise AppError("REASON_REQUIRED", "Give a reason for the stage change.", 422)
                record_action(
                    database,
                    identity,
                    application,
                    decision,
                    settings,
                    composed=True,
                    connection_override=db,
                )
            return {"action": decision.action if decision else "email"}

        def send(state: MailState) -> MailState:
            queue_outcome(
                db,
                settings,
                tenant,
                actor,
                application,
                payload.request_id,
                state["action"],
                payload.body,
                None,
                subject_line=payload.subject,
                reply_to=payload.reply_to,
            )
            return {"status": "queued"}

        graph = StateGraph(MailState)
        graph.add_node("confirm", confirm)
        graph.add_node("send", send)
        graph.add_edge(START, "confirm")
        graph.add_edge("confirm", "send")
        graph.add_edge("send", END)
        result = graph.compile().invoke({"application": str(application)})
        return {"status": result["status"]}
