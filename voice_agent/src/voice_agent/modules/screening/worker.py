"""Drive durable work without holding a lease during live media."""

import asyncio
import logging
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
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
from voice_agent.modules.screening.call_service import CallService, LinesBusy
from voice_agent.modules.screening.contracts import Job
from voice_agent.modules.screening.grading import GradeOutputError, GradeProvider, grade
from voice_agent.modules.screening.pool import Step

logger = logging.getLogger(__name__)
POLL_SECONDS = 0.25
SWEEP_SECONDS = 60
LINES_BUSY_DELAY = timedelta(seconds=15)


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

    @asynccontextmanager
    async def stream_consumer(
        self, types: tuple[str, ...], url: str, stream: str, slot: int
    ) -> AsyncIterator[Step]:
        """Give each pool task its own Redis connection and a stable consumer name."""
        name = f"{socket.gethostname()}-{os.getpid()}-{stream.rsplit(':', 1)[-1]}-{slot}"
        dispatch = ScreeningDispatch(url, stream, name)
        try:
            yield partial(self.step, types, dispatch)
        finally:
            await dispatch.redis.aclose()

    async def step(self, types: tuple[str, ...], dispatch: ScreeningDispatch) -> bool:
        """Run one stream entry; return false when the stream had nothing to deliver."""
        item = await dispatch.next()
        if item is None:
            return False
        entry, tenant, job_id = item
        try:
            await self.one(types, tenant, job_id)
        except (DatabaseError, RedisError):
            # Infrastructure is down; leave the entry pending so it is reclaimed later.
            raise
        except Exception as error:
            await dispatch.dead_letter(
                entry, {"tenant": str(tenant), "job": str(job_id)}, type(error).__name__
            )
            return True
        await dispatch.ack(entry)
        return True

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
        except LinesBusy:
            owned = await self.jobs.postpone(job, LINES_BUSY_DELAY)
            outcome = "lines_busy" if owned else "lease_lost"
            annotate(observation, outcome=outcome, output={"outcome": outcome})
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
            if not retry and target_id is not None:
                if job.job_type == "grade_screening":
                    await self.screenings.grading_failed(job, target_id)
                else:
                    await self.calls.abandon(job, target_id)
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
