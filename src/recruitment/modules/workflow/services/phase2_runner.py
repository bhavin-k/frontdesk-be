"""Run intake and screening email jobs on their local Redis queues."""

import argparse
import logging
import time
from contextlib import suppress

from redis.exceptions import RedisError

from recruitment.common.services.observability import connect, shutdown
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.core.logging import configure_provider_logging
from recruitment.modules.cv_matching.models.embedding_refresh import queue_legacy_embeddings
from recruitment.modules.document_processing.adapters.conversion import GotenbergConverter
from recruitment.modules.document_processing.adapters.documents import ClamAVScanner
from recruitment.modules.email.services.gmail_polling import schedule as schedule_gmail
from recruitment.modules.email.services.outlook_polling import POLL_SECONDS, schedule
from recruitment.modules.phase2 import Phase2
from recruitment.modules.workflow.adapters.streams import StreamDispatch

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--queue", choices=("files", "email"))
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    configure_provider_logging()
    settings = Settings.model_validate({})
    if not settings.phase2_database_url or not settings.sarvam_api_key:
        parser.error("Configure the local Phase 2 database and Sarvam API key.")
    if arguments.queue and not settings.redis_url:
        parser.error("Set RECRUITMENT_REDIS_URL to run a dedicated queue.")
    queues = (arguments.queue,) if arguments.queue else ("files", "email")
    feature = Phase2.configured(
        settings,
        ClamAVScanner(settings.clamav_host, settings.clamav_port),
        GotenbergConverter(
            settings.document_converter_url, settings.document_conversion_timeout_seconds
        ),
    )
    feature.worker.telemetry = connect(
        settings.langfuse_public_key,
        settings.langfuse_secret_key,
        settings.langfuse_base_url,
        settings.langfuse_environment or settings.environment,
    )
    refresh_scheduled = False
    next_mailbox_poll = 0.0
    dispatch = (
        StreamDispatch(feature.database, settings.redis_url.get_secret_value())
        if settings.redis_url
        else None
    )
    try:
        with suppress(KeyboardInterrupt):
            while True:
                try:
                    if not refresh_scheduled:
                        scheduled = 0
                        if "files" in queues:
                            with feature.database.transaction() as connection:
                                scheduled = queue_legacy_embeddings(connection)
                        refresh_scheduled = True
                        if scheduled:
                            logger.info("phase2.embedding_refresh_queued count=%s", scheduled)
                        logger.info("Phase 2 worker ready queues=%s", ",".join(queues))
                    if dispatch:
                        if (
                            "email" in queues
                            and settings.composio_mode == "live"
                            and time.monotonic() >= next_mailbox_poll
                        ):
                            schedule(feature.database)
                            schedule_gmail(feature.database)
                            next_mailbox_poll = time.monotonic() + POLL_SECONDS
                        extra = ("screening",) if "files" in queues else ()
                        dispatch.publish_due(*queues, *extra)
                        busy = any(
                            [dispatch.consume(queue, feature.worker.run_once) for queue in queues]
                        )
                    else:
                        busy = feature.worker.run_once()
                except (AppError, RedisError) as exc:
                    logger.warning("phase2.worker_unavailable error=%s", type(exc).__name__)
                    if arguments.once:
                        raise
                    busy = False
                if arguments.once:
                    return
                if not busy:
                    time.sleep(settings.worker_poll_seconds)
    finally:
        if dispatch:
            dispatch.redis.close()
        shutdown(feature.worker.telemetry)
