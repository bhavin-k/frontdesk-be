from uuid import UUID

from recruitment.common.models.database import Connection, Row
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import (
    JOB_PREFIX,
    enqueue,
    missing,
    update_asset,
)
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member


def request_rematch(
    connection: Connection, identity: ActorIdentity, revision: UUID, request: UUID
) -> Row:
    tenant = identity.tenant_id
    actor = ensure_member(connection, identity)
    row = connection.execute(
        """SELECT r.is_searchable,a.id FROM frontdesk.resume_revisions r
           JOIN frontdesk.assets a ON (a.tenant_id,a.id)=(r.tenant_id,r.source_asset_id)
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
           WHERE r.tenant_id=%s AND r.id=%s AND a.kind='cv' AND a.metadata ? 'phase2_batch'
             AND a.deleted_at IS NULL
             AND (a.retention_expires_at IS NULL OR a.retention_expires_at>now())
             AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
             AND a.metadata->>'status' IS DISTINCT FROM 'archived'""",
        (tenant, revision),
    ).fetchone()
    if row is None:
        raise missing()
    if not row["is_searchable"]:
        raise AppError("CV_NOT_READY", "Only the current indexed CV can be matched again.", 409)
    key = f"rematch-cv:{revision}:{request}"
    previous = connection.execute(
        "SELECT id,status FROM frontdesk.workflow_jobs WHERE tenant_id=%s AND dedupe_key=%s",
        (tenant, JOB_PREFIX + key),
    ).fetchone()
    if previous:
        return previous
    active = connection.execute(
        """SELECT id,status FROM frontdesk.workflow_jobs
           WHERE tenant_id=%s AND job_type='match_cv' AND dedupe_key LIKE 'phase2:%%'
             AND status IN ('queued','leased')
             AND (payload->>'revision'=%s OR payload->>'cv'=%s)
           ORDER BY created_at DESC LIMIT 1""",
        (tenant, str(revision), str(revision)),
    ).fetchone()
    if active:
        return active
    enqueue(
        connection,
        tenant,
        "match_cv",
        key,
        {"action": "retrieve_cv", "revision": str(revision), "rematch": str(request)},
    )
    update_asset(
        connection,
        tenant,
        row["id"],
        status="matching",
        retryable=False,
        code=None,
    )
    queued = connection.execute(
        "SELECT id,status FROM frontdesk.workflow_jobs WHERE tenant_id=%s AND dedupe_key=%s",
        (tenant, JOB_PREFIX + key),
    ).fetchone()
    if queued is None:
        raise missing()
    append(
        connection,
        AuditEvent(
            queued["id"],
            tenant,
            actor,
            "phase2.cv.rematch_requested",
            "resume_revision",
            revision,
            {},
        ),
    )
    return queued
