"""Drive durable work without holding a lease during live media."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

import httpx
from langfuse import Langfuse
from psycopg import Error as DatabaseError
from redis.exceptions import RedisError

from voice_agent.adapters.jobs import Jobs
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.streams import ScreeningDispatch
from voice_agent.core.config import ProviderName
from voice_agent.core.observability import Observation, annotate, screening_session, workflow
from voice_agent.modules.screening.call_service import CallService
from voice_agent.modules.screening.contracts import Job
from voice_agent.modules.screening.grading import GradeOutputError, GradeProvider, grade

logger = logging.getLogger(__name__)
POLL_SECONDS = 0.25
SWEEP_SECONDS = 60


class Worker:
    """Process only jobs owned by the standalone screening service."""

    def __init__(
        self,
        jobs: Jobs,
        calls: CallService,
        screenings: Screenings,
        grader: Callable[[ProviderName], Awaitable[GradeProvider | None]],
        telemetry: Langfuse | None = None,
    ) -> None:
        self.jobs, self.calls, self.screenings, self.grader = jobs, calls, screenings, grader
        self.telemetry = telemetry

    async def run(self, types: tuple[str, ...]) -> None:
        """Recover due jobs after startup or after a temporary database failure."""
        while True:
            try:
                if await self.one(types):
                    continue
            except DatabaseError as error:
                logger.info("worker_database_unavailable", extra={"error": type(error).__name__})
            await asyncio.sleep(POLL_SECONDS)

    async def sweep_calls(self) -> None:
        """Periodically close calls whose carrier hangup was lost."""
        while True:
            try:
                await self.calls.sweep()
            except (DatabaseError, httpx.HTTPError) as error:
                logger.info("call_sweep_unavailable", extra={"error": type(error).__name__})
            await asyncio.sleep(SWEEP_SECONDS)

    async def run_stream(self, types: tuple[str, ...], dispatch: ScreeningDispatch) -> None:
        try:
            while True:
                try:
                    if item := await dispatch.next():
                        entry, tenant, job_id = item
                        await self.one(types, tenant, job_id)
                        await dispatch.ack(entry)
                        continue
                except (DatabaseError, RedisError) as error:
                    logger.info(
                        "screening_queue_unavailable", extra={"error": type(error).__name__}
                    )
                await asyncio.sleep(POLL_SECONDS)
        finally:
            await dispatch.redis.aclose()

    async def one(
        self, types: tuple[str, ...], tenant: UUID | None = None, job_id: UUID | None = None
    ) -> bool:
        """Run the next leased job and record its outcome."""
        job = await (self.jobs.claim(types, tenant, job_id) if job_id else self.jobs.claim(types))
        if job is None:
            return False
        identifier = job.payload.get("screening_id", "")
        try:
            session = screening_session(job.tenant_id, UUID(identifier))
        except ValueError:
            session = None
        with workflow(
            self.telemetry,
            f"voice.{job.job_type}",
            flow="voice.screening",
            session=session,
            input_fields={"action": job.job_type, "attempt": job.attempt_count},
            attempt=job.attempt_count,
            queue_delay_ms=job.queue_delay_ms,
        ) as observation:
            if observation is not None:
                logger.info(
                    "voice_job_trace",
                    extra={"job_id": str(job.id), "trace_id": observation.trace_id},
                )
            await self.execute(job, observation)
        return True

    async def execute(self, job: Job, observation: Observation | None) -> None:
        target_id = None
        try:
            key = "screening_id" if job.job_type == "grade_screening" else "attempt_id"
            target_id = UUID(job.payload[key])
            finished = await self.dispatch(job, target_id)
        except Exception as error:
            logger.warning(
                "voice_job_failed",
                extra={
                    "job_id": str(job.id),
                    "job_type": job.job_type,
                    "error": type(error).__name__,
                    "reason": str(error) if isinstance(error, GradeOutputError) else None,
                },
            )
            retry = target_id is not None and job.attempt_count < job.max_attempts
            if job.job_type == "grade_screening" and not retry and target_id is not None:
                await self.screenings.grading_failed(job, target_id)
            owned = await self.jobs.finish(job, error=True, retry=retry)
            outcome = ("retry_scheduled" if retry else "failed") if owned else "lease_lost"
            annotate(
                observation,
                level="ERROR",
                status=type(error).__name__,
                outcome=outcome,
                output={"outcome": outcome, "error_type": type(error).__name__},
            )
        else:
            owned = await self.jobs.finish(job, retry=not finished)
            outcome = ("succeeded" if finished else "retry_pending") if owned else "lease_lost"
            annotate(observation, outcome=outcome, output={"outcome": outcome})

    async def dispatch(self, job: Job, target_id: UUID) -> bool:
        """Route a validated job type to its bounded service operation."""
        if job.job_type == "dial_attempt":
            return await self.calls.dial(job, target_id)
        if job.job_type == "reconcile_call":
            return await self.calls.reconcile(job, target_id)
        await grade(self.screenings, job, target_id, self.grader)
        return True
