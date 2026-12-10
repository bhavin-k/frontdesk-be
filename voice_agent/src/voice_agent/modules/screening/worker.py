"""Drive durable work without holding a lease during live media."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from psycopg import Error as DatabaseError

from voice_agent.adapters.jobs import Jobs
from voice_agent.adapters.screenings import Screenings
from voice_agent.core.config import ProviderName
from voice_agent.modules.screening.call_service import CallService
from voice_agent.modules.screening.contracts import Job
from voice_agent.modules.screening.grading import GradeOutputError, GradeProvider, grade

logger = logging.getLogger(__name__)
POLL_SECONDS = 0.25


class Worker:
    """Process only jobs owned by the standalone screening service."""

    def __init__(
        self,
        jobs: Jobs,
        calls: CallService,
        screenings: Screenings,
        grader: Callable[[ProviderName], Awaitable[GradeProvider | None]],
    ) -> None:
        self.jobs, self.calls, self.screenings, self.grader = jobs, calls, screenings, grader

    async def run(self, types: tuple[str, ...]) -> None:
        """Recover due jobs after startup or after a temporary database failure."""
        while True:
            try:
                if await self.one(types):
                    continue
            except DatabaseError as error:
                logger.info("worker_database_unavailable", extra={"error": type(error).__name__})
            await asyncio.sleep(POLL_SECONDS)

    async def one(self, types: tuple[str, ...]) -> bool:
        """Run the next leased job and record its outcome."""
        job = await self.jobs.claim(types)
        if job is None:
            return False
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
            await self.jobs.finish(job, error=True, retry=retry)
        else:
            await self.jobs.finish(job, retry=not finished)
        return True

    async def dispatch(self, job: Job, target_id: UUID) -> bool:
        """Route a validated job type to its bounded service operation."""
        if job.job_type == "dial_attempt":
            await self.calls.dial(job, target_id)
        elif job.job_type == "reconcile_call":
            return await self.calls.reconcile(job, target_id)
        else:
            await grade(self.screenings, job, target_id, self.grader)
        return True
