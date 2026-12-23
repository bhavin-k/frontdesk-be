from uuid import UUID

from psycopg import sql

from recruitment.common.models.database import Connection, Row
from recruitment.common.models.pagination import page_result
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.ats.models.pipeline import PIPELINE, PIPELINE_FILTERS
from recruitment.modules.ats.schemas.pipeline import ApplicationAction, PipelineQuery
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.cv_matching.schemas.assessment import REVIEW_THRESHOLD
from recruitment.modules.email.services.outcomes import queue_outcome
from recruitment.modules.screening.services.information import authored_reply
from recruitment.modules.screening.services.outreach import candidate_thread, enqueue_message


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
        filters.interview_ready,
        REVIEW_THRESHOLD,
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
               AND status IN ('draft','open') ORDER BY lower(title),id""",
            (tenant,),
        ).fetchall()
        candidate = (
            connection.execute(
                """SELECT id,coalesce(full_name,'Candidate details needed') AS name
                   FROM frontdesk.candidates WHERE tenant_id=%s AND id=%s
                   AND (retention_expires_at IS NULL OR retention_expires_at>now())""",
                (tenant, filters.candidate),
            ).fetchone()
            if filters.candidate
            else None
        )
    return {
        **results,
        "counts": {row["step"]: row["total"] for row in counts},
        "openings": openings,
        "candidate": candidate,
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
        details = connection.execute(
            """SELECT s.information_answers,b.starts_at AS screening_starts_at,
                      CASE WHEN b.consent_withdrawn_at IS NULL
                           THEN b.consent_accepted_at END AS screening_consent_at,
                      b.starts_at<=now() AND now()<b.ends_at AS screening_slot_active,
                      EXISTS (
                          SELECT 1 FROM frontdesk.call_attempts ca
                          WHERE (ca.tenant_id,ca.booking_id)=(b.tenant_id,b.id)
                      ) AS automatic_call_scheduled
               FROM frontdesk.screenings s
               LEFT JOIN frontdesk.screening_bookings b
                 ON (b.tenant_id,b.screening_id)=(s.tenant_id,s.id) AND b.status='booked'
               WHERE s.tenant_id=%s AND s.id=%s""",
            (tenant, result["screening_id"]),
        ).fetchone()
        events = connection.execute(
            """WITH application_events AS (
                 SELECT id,event_type,occurred_at,reason,after_data
                 FROM frontdesk.audit_events WHERE tenant_id=%s AND target_id=%s
                   AND event_type IN ('ats.application.action','phase2.match.decided')
                 UNION ALL
                 SELECT m.id,'ats.email',coalesce(m.sent_at,m.received_at,m.created_at),
                        left(m.body_text,12000),
                        jsonb_build_object('action', CASE
                          WHEN m.direction='inbound' THEN 'reply'
                          WHEN m.delivery_status='sent'
                            AND starts_with(m.provider_message_id,'fake:') THEN 'captured'
                          ELSE m.delivery_status END,'direction',m.direction,
                          'subject',m.subject,'from',m.from_address,'to',m.to_address)
                 FROM frontdesk.email_messages m
                 WHERE m.tenant_id=%s AND (m.template_data->>'application_id'=%s::text
                   OR EXISTS (SELECT 1 FROM frontdesk.screenings s
                      WHERE s.tenant_id=m.tenant_id AND s.email_thread_id=m.thread_id
                        AND s.application_id=%s))
                 UNION ALL
                 SELECT b.id,'ats.booking',b.booked_at,NULL,
                        jsonb_build_object('action',b.status,'starts_at',b.starts_at)
                 FROM frontdesk.screenings s JOIN frontdesk.screening_bookings b
                   ON (b.tenant_id,b.screening_id)=(s.tenant_id,s.id)
                 WHERE s.tenant_id=%s AND s.application_id=%s
               ) SELECT * FROM application_events ORDER BY occurred_at DESC,id LIMIT 50""",
            (tenant, application, tenant, application, application, tenant, application),
        ).fetchall()
        for event in events:
            if (event["after_data"] or {}).get("direction") == "inbound" and event["reason"]:
                event["reason"] = authored_reply(event["reason"])
        interview = connection.execute(
            """SELECT after_data->>'interview_at' AS interview_at FROM frontdesk.audit_events
               WHERE tenant_id=%s AND target_id=%s AND event_type='ats.application.action'
                 AND after_data->>'action' IN ('interview','reschedule_interview')
               ORDER BY occurred_at DESC,id DESC LIMIT 1""",
            (tenant, application),
        ).fetchone()
    combined = result.get("interview_score")
    return {
        **result,
        "interview_ready": combined is not None and combined > REVIEW_THRESHOLD,
        "events": events,
        "interview_at": interview["interview_at"] if interview else None,
        "information_answers": details["information_answers"] if details else {},
        "screening_starts_at": details["screening_starts_at"] if details else None,
        "screening_consent_at": details["screening_consent_at"] if details else None,
        "screening_slot_active": bool(details and details["screening_slot_active"]),
        "automatic_call_scheduled": bool(details and details["automatic_call_scheduled"]),
    }


def record_action(
    database: SharedDatabase,
    identity: ActorIdentity,
    application: UUID,
    payload: ApplicationAction,
    settings: Settings | None = None,
) -> Row:
    tenant = identity.tenant_id
    with database.transaction() as connection:
        lock(connection, f"ats-application:{tenant}:{application}")
        lock(connection, f"phase2-tenant:{tenant}")
        member = ensure_member(connection, identity)
        current = connection.execute(
            """SELECT a.stage,EXISTS (
                   SELECT 1 FROM frontdesk.screenings s WHERE s.tenant_id=a.tenant_id
                     AND s.application_id=a.id AND s.status='completed'
               ) AS completed_screening FROM frontdesk.applications a
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,a.candidate_id)
               WHERE a.tenant_id=%s AND a.id=%s
                 AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
               FOR UPDATE OF a""",
            (tenant, application),
        ).fetchone()
        if not current:
            raise missing()
        data = {
            "action": payload.action,
            "interview_at": payload.interview_at.isoformat() if payload.interview_at else None,
        }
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
                   AND after_data->>'action'=%s AND reason=%s
                   AND after_data->>'interview_at' IS NOT DISTINCT FROM %s""",
                (
                    tenant,
                    payload.request_id,
                    application,
                    payload.action,
                    payload.note.strip(),
                    data["interview_at"],
                ),
            ).fetchone()
            if duplicate is None:
                raise AppError("IDEMPOTENCY_CONFLICT", "This action has already been used.", 409)
        else:
            stage = current["stage"]
            if stage in {"rejected", "withdrawn", "archived"}:
                raise AppError("APPLICATION_CLOSED", "This application is closed.", 409)
            if payload.action in {"pause", "resume"}:
                connection.execute(
                    """UPDATE frontdesk.applications
                       SET automation_paused_at=CASE WHEN %s THEN now() ELSE NULL END,
                           updated_at=now() WHERE tenant_id=%s AND id=%s""",
                    (payload.action == "pause", tenant, application),
                )
                if payload.action == "resume":
                    connection.execute(
                        """UPDATE frontdesk.workflow_jobs j SET run_at=now()
                           FROM frontdesk.screenings s WHERE j.tenant_id=s.tenant_id
                             AND s.tenant_id=%s AND s.application_id=%s
                             AND j.payload->>'screening'=s.id::text AND j.job_type='send_email'
                             AND j.status='queued'""",
                        (tenant, application),
                    )
            elif payload.action == "reschedule":
                reschedule(connection, tenant, application, payload.request_id)
            elif payload.action == "reschedule_interview":
                if stage != "interview" or settings is None:
                    raise AppError(
                        "INTERVIEW_UNAVAILABLE", "There is no human interview to reschedule.", 409
                    )
                queue_outcome(
                    connection,
                    settings,
                    tenant,
                    member,
                    application,
                    payload.request_id,
                    payload.action,
                    payload.note,
                    payload.interview_at,
                )
                connection.execute(
                    """UPDATE frontdesk.applications SET updated_at=now()
                       WHERE tenant_id=%s AND id=%s""",
                    (tenant, application),
                )
            elif payload.action in {"interview", "reject"}:
                if payload.action == "interview" and stage == "interview":
                    raise AppError(
                        "INTERVIEW_ALREADY_SCHEDULED",
                        "Use Reschedule interview to change the interview time.",
                        409,
                    )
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
                if settings and (
                    payload.action == "interview"
                    or stage in {"screened", "interview"}
                    or current["completed_screening"]
                ):
                    queue_outcome(
                        connection,
                        settings,
                        tenant,
                        member,
                        application,
                        payload.request_id,
                        payload.action,
                        payload.note,
                        payload.interview_at,
                    )
                connection.execute(
                    """UPDATE frontdesk.applications SET stage=%s,updated_at=now()
                       WHERE tenant_id=%s AND id=%s""",
                    (next_stage, tenant, application),
                )
    return application_details(database, tenant, application)


def reschedule(connection: Connection, tenant: UUID, application: UUID, request: UUID) -> None:
    screening = connection.execute(
        """SELECT id FROM frontdesk.screenings
           WHERE tenant_id=%s AND application_id=%s AND status IN ('booked','awaiting_rebooking')
             AND reschedule_count<3 ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
        (tenant, application),
    ).fetchone()
    if not screening:
        raise AppError("BOOKING_UNAVAILABLE", "There is no screening to reschedule.", 409)
    screening_id = screening["id"]
    thread = candidate_thread(connection, tenant, screening_id)
    if not thread or thread["automation_paused_at"] or thread["email_opt_out_at"]:
        raise AppError(
            "BOOKING_UNAVAILABLE", "This application cannot send a reschedule email.", 409
        )
    active = connection.execute(
        """SELECT 1 FROM frontdesk.call_attempts WHERE tenant_id=%s AND screening_id=%s
           AND status IN ('dial_unknown','dialing','ringing','answered','in_progress') LIMIT 1""",
        (tenant, screening_id),
    ).fetchone()
    if active:
        raise AppError("CALL_IN_PROGRESS", "Wait for the screening call to finish.", 409)
    connection.execute(
        """UPDATE frontdesk.screening_bookings SET status='cancelled',cancelled_at=now()
           WHERE tenant_id=%s AND screening_id=%s AND status='booked'""",
        (tenant, screening_id),
    )
    connection.execute(
        """UPDATE frontdesk.call_attempts SET status='cancelled'
           WHERE tenant_id=%s AND screening_id=%s AND status='queued'""",
        (tenant, screening_id),
    )
    connection.execute(
        """UPDATE frontdesk.screenings SET status='awaiting_rebooking',
                  reschedule_count=reschedule_count+1,updated_at=now()
           WHERE tenant_id=%s AND id=%s""",
        (tenant, screening_id),
    )
    enqueue_message(
        connection,
        tenant,
        thread,
        f"rebook:{request}",
        "Please choose a new time for your screening.",
    )
