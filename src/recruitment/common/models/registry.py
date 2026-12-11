"""Register SQLAlchemy metadata for Alembic and schema diagnostics."""

from importlib import import_module

from recruitment.common.models.base import Base

MODEL_PACKAGES = (
    "recruitment.common.models.application",
    "recruitment.common.models.candidate",
    "recruitment.common.models.idempotency_record",
    "recruitment.common.models.opening",
    "recruitment.common.models.resume",
    "recruitment.common.models.tenant",
    "recruitment.common.models.tenant_member",
    "recruitment.modules.alerts.models.automation",
    "recruitment.modules.auth.models.auth_session",
    "recruitment.modules.auth.models.better_auth",
    "recruitment.modules.auth.models.login_attempt",
    "recruitment.modules.auth.models.user",
    "recruitment.modules.candidates.models.contact",
    "recruitment.modules.careers.models.careers",
    "recruitment.modules.company.models.offers",
    "recruitment.modules.company.models.workspace",
    "recruitment.modules.document_processing.models.resume_extraction",
    "recruitment.modules.document_processing.models.resume_file",
    "recruitment.modules.email.models.communications",
    "recruitment.modules.email.models.phase2",
    "recruitment.modules.intake.models.cv_upload",
    "recruitment.modules.interviews.models.interviews",
    "recruitment.modules.openings.models.criteria_version",
    "recruitment.modules.openings.models.job_criterion",
    "recruitment.modules.openings.models.openings",
    "recruitment.modules.ranking.models.ranking",
    "recruitment.modules.retention.models.candidate_tombstone",
    "recruitment.modules.retention.models.retention_setting",
    "recruitment.modules.scoring.models.criterion_result",
    "recruitment.modules.scoring.models.match_run",
    "recruitment.modules.scoring.models.matching",
    "recruitment.modules.scoring.models.review_decision",
    "recruitment.modules.screening.models.screening",
    "recruitment.modules.workflow.models.failed_job",
    "recruitment.modules.workflow.models.job",
    "recruitment.modules.workflow.models.outbox",
)

for module in MODEL_PACKAGES:
    import_module(module)

MODEL_METADATA = Base.metadata
