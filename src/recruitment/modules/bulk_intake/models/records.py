from typing import Any
from uuid import UUID, uuid5

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.observability import current_trace_link
from recruitment.core.errors import AppError

BATCH_EVENT = "phase2.batch.created"
JOB_PREFIX = "phase2:"
DEFAULT_ATTEMPTS = 3
# Six attempts with doubling backoff retry mail work for about five minutes.
MAIL_ATTEMPTS = {"process_email": 6, "send_email": 6}


def missing() -> AppError:
    return AppError("PHASE2_NOT_FOUND", "The Phase 2 record was not found.", 404)


def read_batch(connection: Connection, tenant: UUID, batch: UUID) -> Row:
    row = connection.execute(
        """SELECT id, after_data FROM frontdesk.audit_events
           WHERE tenant_id = %s AND id = %s AND event_type = %s""",
        (tenant, batch, BATCH_EVENT),
    ).fetchone()
    if row is None:
        raise missing()
    return row


def read_asset(
    connection: Connection, tenant: UUID, file: UUID, *, for_update: bool = False
) -> Row:
    statement = """SELECT * FROM frontdesk.assets WHERE tenant_id = %s AND id = %s
                   AND deleted_at IS NULL AND metadata ? 'phase2_batch'"""
    if for_update:
        statement += " FOR UPDATE"
    row = connection.execute(statement, (tenant, file)).fetchone()
    if row is None:
        raise missing()
    return row


def update_asset(connection: Connection, tenant: UUID, file: UUID, **metadata: Any) -> None:
    connection.execute(
        """UPDATE frontdesk.assets SET metadata = metadata || %s
           WHERE tenant_id = %s AND id = %s AND deleted_at IS NULL
             AND metadata->>'status' IS DISTINCT FROM 'archived'""",
        (Jsonb(metadata), tenant, file),
    )


def enqueue(connection: Connection, tenant: UUID, job: str, key: str, payload: Row) -> None:
    if link := current_trace_link():
        payload = {**payload, "langfuse": link}
    connection.execute(
        """INSERT INTO frontdesk.workflow_jobs
           (tenant_id, job_type, dedupe_key, payload, max_attempts)
           VALUES (%s, %s, %s, %s, %s) ON CONFLICT (tenant_id, dedupe_key) DO NOTHING""",
        (
            tenant,
            job,
            f"{JOB_PREFIX}{key}",
            Jsonb(payload),
            MAIL_ATTEMPTS.get(job, DEFAULT_ATTEMPTS),
        ),
    )


def requeue(
    connection: Connection, tenant: UUID, key: str, statuses: tuple[str, ...] = ("failed",)
) -> bool:
    """Run a finished job again with a fresh set of attempts."""
    return bool(
        connection.execute(
            """UPDATE frontdesk.workflow_jobs
               SET status='queued', run_at=now(), attempt_count=0,
                   completed_at=NULL, last_error_code=NULL, updated_at=now()
               WHERE tenant_id=%s AND dedupe_key=%s AND status=ANY(%s)""",
            (tenant, f"{JOB_PREFIX}{key}", list(statuses)),
        ).rowcount
    )


def manifest_id(batch: UUID, index: int) -> UUID:
    return uuid5(batch, str(index))
