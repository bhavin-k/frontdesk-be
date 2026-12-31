"""Composition for the Phase 2 modules."""

from dataclasses import dataclass
from pathlib import Path

from langfuse import Langfuse

from recruitment.common.models.providers import DocumentConverter, MalwareScanner
from recruitment.common.services.database import LocalAssets, SharedDatabase
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.config import Settings
from recruitment.modules.bulk_intake.services.batches import BulkIntake
from recruitment.modules.bulk_intake.services.candidates import CandidateIntake
from recruitment.modules.bulk_intake.services.worker import JobWorker
from recruitment.modules.cv_matching.adapters.embeddings import SarvamEmbeddings
from recruitment.modules.cv_matching.services.matching import Matcher
from recruitment.modules.document_processing.adapters.conversion import GotenbergConverter
from recruitment.modules.document_processing.adapters.documents import ClamAVScanner
from recruitment.modules.document_processing.services.previews import DocumentPreviews
from recruitment.modules.document_processing.services.processor import DocumentProcessor
from recruitment.modules.hr_review.services.review import HRReview
from recruitment.modules.jd_indexing.services.publication import JobIndex


@dataclass(frozen=True, slots=True)
class Phase2:
    database: SharedDatabase
    batches: BulkIntake
    candidates: CandidateIntake
    jobs: JobIndex
    review: HRReview
    previews: DocumentPreviews
    worker: JobWorker
    telemetry: Langfuse | None = None
    recordings_dir: Path = Path("voice_agent/var/recordings")
    settings: Settings | None = None

    @classmethod
    def configured(
        cls,
        settings: Settings,
        scanner: MalwareScanner,
        converter: DocumentConverter,
        *,
        pool_size: int | None = None,
    ) -> "Phase2":
        database = SharedDatabase(
            settings.phase2_database_url, local_docker=settings.local_docker, pool_size=pool_size
        )
        storage = LocalAssets(settings.phase2_asset_dir)
        sarvam = SarvamDocuments(
            settings.sarvam_api_key.get_secret_value() if settings.sarvam_api_key else None,
            settings.llm_timeout_seconds,
            profile_model=settings.profile_model,
            grader_model=settings.grader_model,
            output_tokens=settings.llm_output_tokens,
        )
        embeddings = SarvamEmbeddings(sarvam)
        return cls(
            database,
            BulkIntake(database, storage),
            CandidateIntake(database),
            JobIndex(database),
            HRReview(database),
            DocumentPreviews(
                database,
                storage,
                ClamAVScanner(settings.clamav_host, settings.clamav_port),
                GotenbergConverter(
                    settings.document_converter_url, settings.document_conversion_timeout_seconds
                ),
            ),
            JobWorker(
                database,
                storage,
                DocumentProcessor(sarvam, scanner, converter),
                embeddings,
                Matcher(database, sarvam, embeddings),
                settings.recordings_dir,
                settings,
            ),
            recordings_dir=settings.recordings_dir,
            settings=settings,
        )
