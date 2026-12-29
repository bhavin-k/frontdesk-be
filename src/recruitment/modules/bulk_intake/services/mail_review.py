from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member

# Only intake exceptions belong here. Screening replies and successful imports are protected.
QUEUE = """
    FROM frontdesk.email_messages m
    LEFT JOIN frontdesk.workflow_jobs w ON w.tenant_id=m.tenant_id
      AND w.dedupe_key='phase2:review-mail:' || (m.template_data->>'review_job')
    WHERE m.tenant_id=%s AND m.direction='inbound'
      AND (m.kind='application_intake' OR (m.kind='reply:flagged'
           AND m.template_data->>'intent'='unrelated'))
      AND NOT (m.template_data ? 'cleared')
      AND (w.status IS NULL OR w.status NOT IN ('queued','leased'))
      AND (m.template_data->>'batch' IS NULL OR (
        NOT EXISTS (SELECT 1 FROM frontdesk.assets a WHERE a.tenant_id=m.tenant_id
          AND a.metadata->>'phase2_batch'=m.template_data->>'batch'
          AND a.metadata->>'status' NOT IN ('failed','rejected','needs_review'))
        AND (m.template_data ? 'attachment_errors' OR EXISTS (
          SELECT 1 FROM frontdesk.assets a WHERE a.tenant_id=m.tenant_id
          AND a.metadata->>'phase2_batch'=m.template_data->>'batch'
          AND a.deleted_at IS NULL
          AND a.metadata->>'status' IN ('failed','rejected','needs_review')))))
"""


def incoming_emails(hr: ActorIdentity, database: SharedDatabase, offset: int = 0) -> Row:
    with database.transaction() as db:
        items = db.execute(
            """SELECT m.id,m.from_address,m.subject,m.received_at,
                      CASE WHEN w.status='failed' THEN 'failed'
                           WHEN m.template_data->>'batch' IS NOT NULL THEN 'rejected'
                           ELSE m.template_data->>'intent' END AS intent,
                      left(m.body_text,2000) AS preview,m.template_data->'files' AS files """
            + QUEUE
            + " ORDER BY m.received_at DESC,m.id DESC LIMIT 21 OFFSET %s",
            (hr.tenant_id, offset),
        ).fetchall()
        conflicts = db.execute(
            """SELECT id,original_filename AS name FROM frontdesk.assets
               WHERE tenant_id=%s AND kind='cv' AND metadata->>'status'='identity_review'
               AND deleted_at IS NULL
               AND (retention_expires_at IS NULL OR retention_expires_at>now())
               ORDER BY created_at DESC,id DESC""",
            (hr.tenant_id,),
        ).fetchall()
    return {"items": items[:20], "more": len(items) > 20, "conflicts": conflicts}


def reprocess(message_id: UUID, hr: ActorIdentity, database: SharedDatabase) -> Row:
    with database.transaction() as db:
        actor = ensure_member(db, hr)
        row = db.execute(
            "SELECT m.mailbox_id,m.provider_message_id "
            + QUEUE
            + " AND m.id=%s FOR UPDATE OF m",
            (hr.tenant_id, message_id),
        ).fetchone()
        if not row:
            raise AppError("STALE", "This email is no longer waiting for review.", 409)
        job = uuid4()
        db.execute(
            """UPDATE frontdesk.email_messages SET template_data=template_data || %s
               WHERE tenant_id=%s AND id=%s""",
            (Jsonb({"review_job": str(job)}), hr.tenant_id, message_id),
        )
        enqueue(
            db,
            hr.tenant_id,
            "process_email",
            f"review-mail:{job}",
            {
                "action": "record_screening_reply",
                "mailbox": str(row["mailbox_id"]),
                "provider_message": row["provider_message_id"],
                "review_job": str(job),
            },
        )
        append(
            db,
            AuditEvent(
                job, hr.tenant_id, actor, "phase2.mail.reprocess", "email_message", message_id, {}
            ),
        )
    return {"status": "queued"}


def clear_mail(hr: ActorIdentity, database: SharedDatabase) -> Row:
    with database.transaction() as db:
        actor = ensure_member(db, hr)
        result = db.execute(
            """UPDATE frontdesk.email_messages SET subject='',body_text='',from_address='',
               template_data='{"cleared":true}'::jsonb WHERE tenant_id=%s AND id IN (SELECT m.id """
            + QUEUE
            + ")",
            (hr.tenant_id, hr.tenant_id),
        )
        append(
            db,
            AuditEvent(
                uuid4(),
                hr.tenant_id,
                actor,
                "phase2.mail.cleared",
                "workspace",
                hr.tenant_id,
                {"count": result.rowcount},
            ),
        )
    return {"count": result.rowcount}
