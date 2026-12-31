"""Durable queue for dial, reconciliation and grading jobs."""

from datetime import timedelta
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from voice_agent.adapters.database import Database
from voice_agent.core.config import FIXTURE_TENANT_SLUG
from voice_agent.modules.screening.contracts import Job

DIAL_JOBS = ("dial_attempt", "reconcile_call")
GRADE_JOBS = ("grade_screening",)
LEASE_SECONDS = 90
GRADE_LEASE_SECONDS = 600


async def enqueue(
    conn: AsyncConnection[DictRow],
    tenant_id: UUID,
    job_type: str,
    key: str,
    payload: dict[str, str],
    *,
    delay: timedelta = timedelta(0),
    max_attempts: int = 3,
) -> None:
    """Queue work in the same transaction as the associated business state."""
    await conn.execute(
        """
        INSERT INTO workflow_jobs (tenant_id, job_type, dedupe_key, payload, run_at, max_attempts)
        VALUES (%s, %s, %s, %s, now() + %s, %s)
        ON CONFLICT (tenant_id, dedupe_key) DO NOTHING
    """,
        (tenant_id, job_type, key, Jsonb(payload), delay, max_attempts),
    )


class Jobs:
    """Lease fixture jobs and jobs for shared ATS workspaces when enabled."""

    def __init__(self, db: Database, *, ats_enabled: bool = False) -> None:
        self.db = db
        self.ats_enabled = ats_enabled

    async def claim(
        self, job_types: tuple[str, ...], tenant: UUID | None = None, job_id: UUID | None = None
    ) -> Job | None:
        """Claim due work or recover it after a worker lease expires."""
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                WITH ready AS (
                    SELECT j.tenant_id, j.id
                    FROM workflow_jobs AS j JOIN tenants AS t ON t.id = j.tenant_id
                    WHERE (t.slug = %s OR (%s AND t.slug = 'recruitment-' || t.id::text))
                      AND job_type = ANY(%s)
                      AND (%s::uuid IS NULL OR j.tenant_id=%s AND j.id=%s)
                      AND ((j.status = 'queued' AND run_at <= now())
                           OR (j.status = 'leased' AND leased_until <= now()))
                    ORDER BY j.run_at, j.id FOR UPDATE OF j SKIP LOCKED LIMIT 1
                )
                UPDATE workflow_jobs AS j SET status = 'leased',
                    attempt_count = LEAST(j.attempt_count + 1, j.max_attempts),
                    lease_token = gen_random_uuid(), leased_until = now() +
                        CASE WHEN j.job_type = 'grade_screening' THEN %s ELSE %s END,
                    updated_at = now()
                FROM ready WHERE (j.tenant_id, j.id) = (ready.tenant_id, ready.id)
                RETURNING j.id, j.tenant_id, j.job_type, j.payload, j.attempt_count,
                    j.max_attempts, j.lease_token, GREATEST(
                        0, EXTRACT(EPOCH FROM (statement_timestamp()-j.run_at))*1000
                    )::bigint AS queue_delay_ms
            """,
                    (
                        FIXTURE_TENANT_SLUG,
                        self.ats_enabled,
                        list(job_types),
                        job_id,
                        tenant,
                        job_id,
                        timedelta(seconds=GRADE_LEASE_SECONDS),
                        timedelta(seconds=LEASE_SECONDS),
                    ),
                )
            ).fetchone()
        return Job.model_validate(row) if row else None

    async def finish(self, job: Job, *, error: bool = False, retry: bool = False) -> bool:
        """Complete or reschedule a job as long as its lease is still ours."""
        status = "queued" if retry else "failed" if error else "succeeded"
        async with self.db.transaction() as conn:
            result = await conn.execute(
                """
                UPDATE workflow_jobs SET status = %s,
                    run_at = CASE WHEN %s THEN now() + %s ELSE run_at END,
                    last_error_code = CASE WHEN %s THEN %s ELSE NULL END,
                    completed_at = CASE WHEN %s THEN NULL ELSE now() END,
                    lease_token = NULL, leased_until = NULL, updated_at = now()
                WHERE (tenant_id, id, lease_token) = (%s, %s, %s) AND status = 'leased'
            """,
                (
                    status,
                    retry,
                    timedelta(seconds=2**job.attempt_count),
                    error,
                    "VOICE_JOB_FAILED",
                    retry,
                    job.tenant_id,
                    job.id,
                    job.lease_token,
                ),
            )
            return result.rowcount == 1

    async def postpone(self, job: Job, delay: timedelta) -> bool:
        """Requeue a job that cannot start yet without spending one of its attempts."""
        async with self.db.transaction() as conn:
            result = await conn.execute(
                """
                UPDATE workflow_jobs SET status = 'queued', run_at = now() + %s,
                    attempt_count = GREATEST(attempt_count - 1, 0),
                    lease_token = NULL, leased_until = NULL, updated_at = now()
                WHERE (tenant_id, id, lease_token) = (%s, %s, %s) AND status = 'leased'
            """,
                (delay, job.tenant_id, job.id, job.lease_token),
            )
            return result.rowcount == 1
