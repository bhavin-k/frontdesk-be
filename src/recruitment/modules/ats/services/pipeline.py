from uuid import UUID

from psycopg import sql

from recruitment.common.models.database import Row
from recruitment.common.models.pagination import page_result
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.ats.models.pipeline import PIPELINE, PIPELINE_FILTERS
from recruitment.modules.ats.schemas.pipeline import ApplicationAction, PipelineQuery
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.cv_matching.schemas.assessment import REVIEW_THRESHOLD


def pipeline(database: SharedDatabase, tenant: UUID, filters: PipelineQuery) -> Row:
    query = sql.SQL(PIPELINE_FILTERS).format(pipeline=sql.SQL(PIPELINE))
    params = (
        tenant,
        tenant,
        REVIEW_THRESHOLD,
        tenant,
        filters.opening,
        filters.opening,
        filters.candidate,
        filters.candidate,
        filters.q.strip(),
    )
    with database.transaction() as connection:
        counts = connection.execute(
            sql.SQL("SELECT step,count(*) AS total FROM ({}) matches GROUP BY step").format(query),
            params,
        ).fetchall()
        results = page_result(
            connection,
            sql.SQL("SELECT * FROM ({}) matches WHERE (%s::text IS NULL OR step=%s)").format(query),
            (*params, filters.step, filters.step),
            sql.SQL("updated_at DESC NULLS LAST,id,job_revision_id"),
            filters.limit,
            filters.offset,
        )
        openings = connection.execute(
            """SELECT id,title FROM frontdesk.job_openings WHERE tenant_id=%s
               AND status='open' ORDER BY lower(title),id""",
            (tenant,),
        ).fetchall()
    return {
        **results,
        "counts": {row["step"]: row["total"] for row in counts},
        "openings": openings,
    }


def application_details(database: SharedDatabase, tenant: UUID, application: UUID) -> Row:
    with database.transaction() as connection:
        result = connection.execute(
            sql.SQL("""SELECT * FROM ({}) applications WHERE application AND id=%s""").format(
                sql.SQL(PIPELINE)
            ),
            (tenant, tenant, REVIEW_THRESHOLD, tenant, application),
        ).fetchone()
        if not result:
            raise missing()
        events = connection.execute(
            """WITH application_events AS (
                 SELECT id,event_type,occurred_at,reason,after_data
                 FROM frontdesk.audit_events WHERE tenant_id=%s AND target_id=%s
                   AND event_type IN ('ats.application.action','phase2.match.decided')
                 UNION ALL
                 SELECT m.id,'ats.email',coalesce(m.sent_at,m.received_at,m.created_at),
                        CASE WHEN m.direction='inbound' THEN left(m.body_text,800) END,
                        jsonb_build_object('action',CASE WHEN m.direction='inbound' THEN 'reply'
                          ELSE m.delivery_status END)
                 FROM frontdesk.screenings s JOIN frontdesk.email_messages m
                   ON (m.tenant_id,m.thread_id)=(s.tenant_id,s.email_thread_id)
                 WHERE s.tenant_id=%s AND s.application_id=%s
                 UNION ALL
                 SELECT b.id,'ats.booking',b.booked_at,NULL,
                        jsonb_build_object('action',b.status,'starts_at',b.starts_at)
                 FROM frontdesk.screenings s JOIN frontdesk.screening_bookings b
                   ON (b.tenant_id,b.screening_id)=(s.tenant_id,s.id)
                 WHERE s.tenant_id=%s AND s.application_id=%s
               ) SELECT * FROM application_events ORDER BY occurred_at DESC,id LIMIT 50""",
            (tenant, application, tenant, application, tenant, application),
        ).fetchall()
    return {**result, "events": events}


def record_action(
    database: SharedDatabase, identity: ActorIdentity, application: UUID, payload: ApplicationAction
) -> Row:
    tenant = identity.tenant_id
    with database.transaction() as connection:
        lock(connection, f"ats-application:{tenant}:{application}")
        lock(connection, f"phase2-tenant:{tenant}")
        member = ensure_member(connection, identity)
        current = connection.execute(
            """SELECT a.stage FROM frontdesk.applications a
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,a.candidate_id)
               WHERE a.tenant_id=%s AND a.id=%s
                 AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
               FOR UPDATE OF a""",
            (tenant, application),
        ).fetchone()
        if not current:
            raise missing()
        data = {"action": payload.action}
        event = append(
            connection,
            AuditEvent(
                payload.request_id,
                tenant,
                member,
                "ats.application.action",
                "application",
                application,
                data,
                payload.note.strip(),
            ),
        )
        if event is None:
            duplicate = connection.execute(
                """SELECT id FROM frontdesk.audit_events WHERE tenant_id=%s AND id=%s
                   AND target_id=%s AND event_type='ats.application.action'
                   AND after_data->>'action'=%s AND reason=%s""",
                (tenant, payload.request_id, application, payload.action, payload.note.strip()),
            ).fetchone()
            if duplicate is None:
                raise AppError("IDEMPOTENCY_CONFLICT", "This action has already been used.", 409)
        else:
            stage = current["stage"]
            if stage in {"rejected", "withdrawn", "archived"}:
                raise AppError("APPLICATION_CLOSED", "This application is closed.", 409)
            if payload.action != "log_call":
                screenings = connection.execute(
                    """SELECT id,status FROM frontdesk.screenings WHERE tenant_id=%s
                       AND application_id=%s AND status IN
                           ('invited','booked','in_progress','awaiting_rebooking','needs_recruiter')
                       FOR UPDATE""",
                    (tenant, application),
                ).fetchall()
                if any(item["status"] == "in_progress" for item in screenings):
                    raise AppError(
                        "CALL_IN_PROGRESS", "Wait for the screening call to finish.", 409
                    )
                active = [item["id"] for item in screenings]
                if active:
                    connection.execute(
                        """UPDATE frontdesk.screenings SET status='cancelled',updated_at=now()
                           WHERE tenant_id=%s AND id=ANY(%s)""",
                        (tenant, active),
                    )
                    connection.execute(
                        """UPDATE frontdesk.screening_bookings
                           SET status='cancelled',cancelled_at=now()
                           WHERE tenant_id=%s AND screening_id=ANY(%s) AND status='booked'""",
                        (tenant, active),
                    )
                    connection.execute(
                        """UPDATE frontdesk.call_attempts SET status='cancelled'
                           WHERE tenant_id=%s AND screening_id=ANY(%s) AND status='queued'""",
                        (tenant, active),
                    )
                next_stage = "interview" if payload.action == "interview" else "rejected"
                connection.execute(
                    """UPDATE frontdesk.applications SET stage=%s,updated_at=now()
                       WHERE tenant_id=%s AND id=%s""",
                    (next_stage, tenant, application),
                )
    return application_details(database, tenant, application)
