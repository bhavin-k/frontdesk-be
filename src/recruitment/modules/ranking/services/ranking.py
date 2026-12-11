import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select

from recruitment.common.models.application import Application
from recruitment.common.models.opening import Opening
from recruitment.common.models.resume import Resume
from recruitment.common.services.persistence import (
    advisory_lock,
    emit,
    existing_request,
    fingerprint,
    missing,
    remember_request,
)
from recruitment.common.services.providers import Providers
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.company.services.workspace import audit
from recruitment.modules.document_processing.models.resume_extraction import ResumeExtraction
from recruitment.modules.ranking.models.ranking import RankingRubric, SectionRanking
from recruitment.modules.ranking.models.ranking_rules import (
    DEFAULT_WEIGHTS,
    RANKING_PROMPT,
    SECTIONS,
    RankingGrades,
    RubricUpdate,
    calculate_ranking,
    source_segments,
)
from recruitment.modules.scoring.adapters.ai import StructuredAI
from recruitment.modules.scoring.adapters.ai_requests import TokenUsage
from recruitment.modules.workflow.models.queue import Lease, WorkerQueue


class RankingService:
    def __init__(self, tenants: TenancyService, settings: Settings) -> None:
        self.tenants, self.settings = tenants, settings

    def rubric(
        self, actor: Principal, tenant: UUID, opening: UUID, payload: RubricUpdate | None = None
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            if not s.get(Opening, opening):
                raise missing()
            advisory_lock(s, f"rubric:{opening}")
            row = s.scalar(
                select(RankingRubric)
                .where(RankingRubric.opening_id == opening)
                .order_by(RankingRubric.version.desc())
                .limit(1)
            )
            if payload:
                if (row.version if row else 0) != payload.expected_version:
                    raise AppError(
                        "STALE_REVISION", "Refresh the ranking weights before saving.", 409
                    )
                row = RankingRubric(
                    id=uuid4(),
                    tenant_id=tenant,
                    opening_id=opening,
                    version=payload.expected_version + 1,
                    weights=payload.weights,
                )
                s.add(row)
                audit(s, actor, tenant, "ranking.rubric_saved", row.id)
            return {
                "version": row.version if row else 0,
                "weights": row.weights if row else DEFAULT_WEIGHTS,
            }

    @staticmethod
    def read(row: SectionRanking) -> dict[str, Any]:
        return {
            "id": row.id,
            "state": row.state,
            "failure_code": row.failure_code,
            "result": row.result,
            "created_at": row.created_at,
            "input_hash": row.input_hash,
            "job_revision": row.snapshot["job"]["revision"],
            "resume_version": row.snapshot["resume_version"],
            "rubric_version": row.snapshot["rubric_version"],
            "model": row.snapshot["model"],
            "prompt_version": row.snapshot["prompt"],
            "mode": row.snapshot["mode"],
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
        }

    def runs(
        self, actor: Principal, tenant: UUID, application: UUID, limit: int, offset: int
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            if not s.get(Application, application):
                raise missing()
            rows = s.scalars(
                select(SectionRanking)
                .where(SectionRanking.application_id == application)
                .order_by(SectionRanking.created_at.desc(), SectionRanking.id)
                .limit(limit)
                .offset(offset)
            )
            return {"items": [self.read(row) for row in rows], "limit": limit, "offset": offset}

    def request(
        self, actor: Principal, tenant: UUID, application: UUID, key: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            old = existing_request(s, tenant, f"ranking:{application}", key, {})
            if old:
                record = s.get(SectionRanking, old)
                if not record:
                    raise missing()
                return self.read(record)
            advisory_lock(s, f"ranking:{application}")
            app = s.get(Application, application)
            if not app:
                raise missing()
            if s.scalar(
                select(SectionRanking.id)
                .where(
                    SectionRanking.application_id == application,
                    SectionRanking.state.in_(["queued", "running", "retry_wait"]),
                )
                .limit(1)
            ):
                raise AppError("RANKING_PENDING", "Wait for the existing ranking to finish.", 409)
            resume = s.get(Resume, app.current_resume_id) if app.current_resume_id else None
            extraction = (
                s.scalar(
                    select(ResumeExtraction).where(ResumeExtraction.upload_id == resume.upload_id)
                )
                if resume
                else None
            )
            job = s.get(Opening, app.opening_id)
            if not resume or not extraction or not job:
                raise AppError(
                    "RESUME_NOT_READY", "Finish CV extraction before requesting a ranking.", 409
                )
            rubric = s.scalar(
                select(RankingRubric)
                .where(RankingRubric.opening_id == job.id)
                .order_by(RankingRubric.version.desc())
                .limit(1)
            )
            snapshot = {
                "job": {
                    "title": job.title,
                    "description": job.job_description,
                    "details": job.details,
                    "revision": job.revision,
                },
                "resume_version": resume.version,
                "resume_id": str(resume.id),
                "sources": source_segments(extraction.pages),
                "rubric_version": rubric.version if rubric else 0,
                "weights": rubric.weights if rubric else DEFAULT_WEIGHTS,
                "model": self.settings.grader_model,
                "prompt": RANKING_PROMPT,
                "provider": self.settings.llm_provider,
                "mode": self.settings.provider_mode,
            }
            if not snapshot["sources"]:
                raise AppError("RESUME_NOT_READY", "The CV has no extracted evidence.", 409)
            row = SectionRanking(
                id=uuid4(),
                tenant_id=tenant,
                application_id=application,
                snapshot=snapshot,
                input_hash=fingerprint(snapshot),
                state="queued",
                input_tokens=0,
                output_tokens=0,
            )
            s.add(row)
            remember_request(s, tenant, f"ranking:{application}", key, {}, row.id)
            emit(s, tenant, "ranking.run", row.id, f"ranking.run:{row.id}")
            audit(s, actor, tenant, "ranking.requested", row.id)
            s.flush()
            return self.read(row)


class RankingJobs:
    def __init__(self, queue: WorkerQueue, providers: Providers) -> None:
        self.queue, self.providers = queue, providers

    def run(self, lease: Lease) -> None:
        with self.queue.owned(lease) as s:
            row = s.get(SectionRanking, lease.aggregate_id)
            if not row or row.state == "completed":
                return
            snapshot = row.snapshot
            row.state, row.failure_code = "running", None
        cfg = self.queue.settings
        if snapshot["provider"] != cfg.llm_provider or snapshot["mode"] != cfg.provider_mode:
            raise ProviderError("RANKING_PROVIDER_CHANGED")
        usage: list[TokenUsage] = []
        if cfg.provider_mode == "fake":
            grades = RankingGrades.model_validate(
                {
                    "sections": [
                        {
                            "section": name,
                            "rating": None,
                            "reason": "Local test mode: no AI assessment was performed.",
                            "evidence_ids": [],
                        }
                        for name in SECTIONS
                    ]
                }
            )
        else:
            if not self.providers.client:
                raise ProviderError("AI_NOT_CONFIGURED")
            ai = StructuredAI(
                self.providers.client,
                snapshot["model"],
                snapshot["prompt"],
                cfg.llm_api(),
                cfg.llm_output_mode,
                request_tokens=cfg.llm_request_tokens,
                output_tokens=cfg.llm_output_tokens,
                chat_disable_thinking=cfg.grader_chat_disable_thinking,
            )
            grades = ai.parse(
                json.dumps(
                    {
                        "job": snapshot["job"],
                        "weights": snapshot["weights"],
                        "evidence": snapshot["sources"],
                    }
                ),
                RankingGrades,
                observe_usage=usage.append,
            )
        result = calculate_ranking(grades, snapshot["weights"], snapshot["sources"])
        with self.queue.owned(lease) as s:
            row = s.get(SectionRanking, lease.aggregate_id)
            if row:
                row.result, row.state, row.failure_code = result, "completed", None
                row.input_tokens += sum(item.input_tokens for item in usage)
                row.output_tokens += sum(item.output_tokens for item in usage)

    def failed(self, lease: Lease, error: ProviderError) -> None:
        with self.queue.owned(lease) as s:
            row = s.get(SectionRanking, lease.aggregate_id)
            if row and row.state != "completed":
                row.state = (
                    "retry_wait"
                    if error.retryable and lease.attempts < self.queue.settings.max_job_attempts
                    else "failed"
                )
                row.failure_code = error.code
