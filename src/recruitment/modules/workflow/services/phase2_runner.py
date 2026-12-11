"""Run the shared-schema intake queue independently of the mailbox worker."""

import argparse
import logging
import time
from contextlib import suppress

from recruitment.common.services.observability import connect, shutdown
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.core.logging import configure_provider_logging
from recruitment.modules.cv_matching.models.embedding_refresh import queue_legacy_embeddings
from recruitment.modules.document_processing.adapters.conversion import GotenbergConverter
from recruitment.modules.document_processing.adapters.documents import ClamAVScanner
from recruitment.modules.phase2 import Phase2

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    configure_provider_logging()
    settings = Settings.model_validate({})
    if not settings.phase2_database_url or not settings.sarvam_api_key:
        parser.error("Configure the local Phase 2 database and Sarvam API key.")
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
    try:
        with suppress(KeyboardInterrupt):
            while True:
                try:
                    if not refresh_scheduled:
                        with feature.database.transaction() as connection:
                            scheduled = queue_legacy_embeddings(connection)
                        refresh_scheduled = True
                        if scheduled:
                            logger.info("phase2.embedding_refresh_queued count=%s", scheduled)
                        logger.info("Phase 2 worker ready. Polling the local queue.")
                    busy = feature.worker.run_once()
                except AppError as exc:
                    logger.warning("phase2.worker_unavailable code=%s", exc.code)
                    if arguments.once:
                        raise
                    busy = False
                if arguments.once:
                    return
                if not busy:
                    time.sleep(settings.worker_poll_seconds)
    finally:
        shutdown(feature.worker.telemetry)
