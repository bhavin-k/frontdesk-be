"""Run Phase 2 queue consumers and the scheduler that relays due jobs to every queue."""

import argparse
import logging
import signal
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from tempfile import gettempdir

from redis.exceptions import RedisError

from recruitment.common.services.observability import connect, shutdown
from recruitment.core.config import PHASE2_QUEUES, Settings
from recruitment.core.errors import AppError
from recruitment.core.logging import configure_provider_logging
from recruitment.modules.cv_matching.models.embedding_refresh import queue_legacy_embeddings
from recruitment.modules.document_processing.adapters.conversion import GotenbergConverter
from recruitment.modules.document_processing.adapters.documents import ClamAVScanner
from recruitment.modules.phase2 import Phase2
from recruitment.modules.retention.services.purge import RetentionPurge, purge_mode
from recruitment.modules.workflow.adapters.streams import StreamDispatch, stream_consumer
from recruitment.modules.workflow.services.elastic_pool import ElasticPool, PoolSize
from recruitment.modules.workflow.services.scheduler import LeaderLock, Scheduler

logger = logging.getLogger(__name__)
# The compose healthcheck reads this file's age to tell a live supervisor from a stuck one.
HEALTH_FILE = Path(gettempdir()) / "frontdesk-worker.alive"
# A job's transaction, its lease heartbeat and one helper that opens its own transaction.
CONNECTIONS_PER_THREAD = 3
SCHEDULER_CONNECTIONS = 2


def queue_list(value: str) -> tuple[str, ...]:
    queues = tuple(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    if not queues or any(queue not in PHASE2_QUEUES for queue in queues):
        raise argparse.ArgumentTypeError(f"Choose from {', '.join(PHASE2_QUEUES)}.")
    return queues


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queues", type=queue_list, default=(), help="comma-separated queues")
    parser.add_argument("--scheduler", action="store_true", help="relay due jobs when leading")
    arguments = parser.parse_args()
    # Stop like Ctrl+C on `docker stop` so threads finish and the leader lock is released.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    logging.basicConfig(level=logging.INFO)
    configure_provider_logging()
    settings = Settings.model_validate({})
    if not settings.phase2_database_url or not settings.sarvam_api_key:
        parser.error("Configure the local Phase 2 database and Sarvam API key.")
    if (arguments.queues or arguments.scheduler) and not settings.redis_url:
        parser.error("Set RECRUITMENT_REDIS_URL to run queues or the scheduler.")
    # With no options one process consumes every Phase 2 queue and leads, as in development.
    queues = arguments.queues or (() if arguments.scheduler else PHASE2_QUEUES)
    lead = arguments.scheduler or not arguments.queues
    threads = sum(settings.worker_bounds(queue)[1] for queue in queues)
    feature = Phase2.configured(
        settings,
        ClamAVScanner(settings.clamav_host, settings.clamav_port),
        GotenbergConverter(
            settings.document_converter_url, settings.document_conversion_timeout_seconds
        ),
        pool_size=threads * CONNECTIONS_PER_THREAD + SCHEDULER_CONNECTIONS,
    )
    feature.worker.telemetry = connect(
        settings.langfuse_public_key,
        settings.langfuse_secret_key,
        settings.langfuse_base_url,
        settings.langfuse_environment or settings.environment,
    )
    try:
        if "intake" in queues:
            with feature.database.transaction() as connection:
                if scheduled := queue_legacy_embeddings(connection):
                    logger.info("phase2.embedding_refresh_queued count=%s", scheduled)
        with suppress(KeyboardInterrupt):
            if settings.redis_url:
                supervise(feature, settings, settings.redis_url.get_secret_value(), queues, lead)
            else:
                poll(feature, settings)
    finally:
        feature.database.close()
        shutdown(feature.worker.telemetry)


def supervise(
    feature: Phase2, settings: Settings, url: str, queues: tuple[str, ...], lead: bool
) -> None:
    monitor = StreamDispatch(feature.database, url)
    scheduler = (
        Scheduler(
            feature.database,
            monitor,
            LeaderLock(monitor.redis),
            poll_mail=settings.composio_mode == "live",
            retention=RetentionPurge(
                feature.database,
                feature.worker.storage,
                settings.recordings_dir,
                purge_mode(settings),
            ).run,
        )
        if lead
        else None
    )
    pools = [
        ElasticPool(
            queue,
            PoolSize(*settings.worker_bounds(queue)),
            settings.worker_idle_seconds,
            partial(stream_consumer, feature.database, url, queue, feature.worker.run_once),
            partial(monitor.backlog, queue),
            poll_seconds=settings.worker_poll_seconds,
        )
        for queue in queues
    ]
    logger.info("Phase 2 worker ready queues=%s scheduler=%s", ",".join(queues), lead)
    passes = ([scheduler.tick] if scheduler else []) + [pool.scale for pool in pools]
    try:
        while True:
            for supervise_pass in passes:
                try:
                    supervise_pass()
                except (AppError, RedisError) as exc:
                    logger.warning("phase2.worker_unavailable error=%s", type(exc).__name__)
            HEALTH_FILE.touch()
            time.sleep(settings.worker_poll_seconds)
    finally:
        for pool in pools:
            pool.stop()
        if scheduler:
            with suppress(RedisError):
                scheduler.lock.release()
        monitor.redis.close()


def poll(feature: Phase2, settings: Settings) -> None:
    """Without Redis, claim due jobs straight from the database in one thread."""
    logger.info("Phase 2 worker ready without Redis")
    while True:
        try:
            busy = feature.worker.run_once()
        except AppError as exc:
            logger.warning("phase2.worker_unavailable error=%s", type(exc).__name__)
            busy = False
        if not busy:
            time.sleep(settings.worker_poll_seconds)
