import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from recruitment.common.services.providers import Providers
from recruitment.core.errors import ProviderError
from recruitment.modules.intake.services.processing import CVProcessor
from recruitment.modules.ranking.services.ranking import RankingJobs
from recruitment.modules.retention.services.deletion import RetentionService
from recruitment.modules.workflow.models.queue import Lease, LeaseLost, WorkerQueue

logger = logging.getLogger(__name__)


class Worker:
    def __init__(
        self,
        queue: WorkerQueue,
        providers: Providers,
    ) -> None:
        self.queue = queue
        self.processor = CVProcessor(queue, providers)
        self.retention = RetentionService(queue)
        self.ranking = RankingJobs(queue, providers)

    @contextmanager
    def heartbeat(self, lease: Lease) -> Iterator[None]:
        stop = threading.Event()

        def pulse() -> None:
            while not stop.wait(max(0.2, self.queue.settings.lease_seconds / 3)):
                try:
                    if not self.queue.renew(lease):
                        return
                except Exception:
                    # Every write also checks the lease. A lost heartbeat cannot authorize a write.
                    logger.warning("job.heartbeat_failed job_id=%s", lease.id)
                    return

        thread = threading.Thread(target=pulse, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)

    def run_once(self) -> bool:
        self.queue.dispatch()
        lease = self.queue.claim()
        if not lease:
            return False
        try:
            with self.heartbeat(lease):
                if lease.attempts > self.queue.settings.max_job_attempts:
                    raise ProviderError("RETRY_EXHAUSTED")
                if lease.kind == "cv.uploaded":
                    self.processor.process(lease)
                elif lease.kind == "ranking.run":
                    self.ranking.run(lease)
                elif lease.kind == "retention.settings_changed":
                    self.retention.recalculate(lease)
                elif lease.kind == "retention.application_due":
                    self.retention.delete_application(lease)
                elif lease.kind == "retention.upload_due":
                    self.retention.delete_upload(lease)
                elif lease.kind == "retention.mail_due":
                    self.retention.delete_mail_source(lease)
                else:
                    raise ProviderError("UNKNOWN_JOB")
                self.queue.finish(lease)
        except LeaseLost:
            logger.warning("job.lease_lost job_id=%s", lease.id)
        except Exception as exc:
            error = exc if isinstance(exc, ProviderError) else ProviderError("PROCESSING_FAILED")
            # Database driver class and SQLSTATE identify schema problems without logging data.
            cause = getattr(exc, "orig", None)
            logger.warning(
                "job.failed job_id=%s kind=%s code=%s type=%s db_error=%s sqlstate=%s",
                lease.id,
                lease.kind,
                error.code,
                type(exc).__name__,
                type(cause).__name__ if cause is not None else "-",
                getattr(cause, "sqlstate", None) or "-",
            )
            with suppress(LeaseLost):
                if lease.kind == "ranking.run":
                    self.ranking.failed(lease, error)
                self.queue.fail(lease, error)
        return True
