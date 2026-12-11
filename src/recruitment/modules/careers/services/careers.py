import hashlib
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, text

from recruitment.common.models.opening import Opening
from recruitment.common.services.persistence import advisory_lock, fingerprint, missing
from recruitment.common.services.providers import Providers
from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.careers.models.careers import JobPublication, PublicSubmission
from recruitment.modules.careers.models.careers_rules import (
    FormQuestion,
    PublicApplication,
    PublicationUpdate,
    grade_answers,
)
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.company.services.workspace import audit
from recruitment.modules.document_processing.adapters.documents import validate_file
from recruitment.modules.intake.models.cv_upload import CVUpload
from recruitment.modules.intake.services.intake import store_cv


class CareersService:
    def __init__(self, db: Database, tenants: TenancyService, providers: Providers) -> None:
        self.db, self.tenants, self.providers = db, tenants, providers

    def publication(self, actor: Principal, tenant: UUID, opening: UUID) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            if not s.get(Opening, opening):
                raise missing()
            row = s.scalar(select(JobPublication).where(JobPublication.opening_id == opening))
            return (
                self.read(row)
                if row
                else {
                    "id": None,
                    "enabled": False,
                    "revision": 0,
                    "questions": [],
                    "consent_text": (
                        "I agree that the company may process my application and CV "
                        "for this recruitment process."
                    ),
                }
            )

    @staticmethod
    def read(row: JobPublication) -> dict[str, Any]:
        return {
            "id": row.id,
            "enabled": row.enabled,
            "revision": row.revision,
            "questions": row.questions,
            "consent_text": row.consent_text,
        }

    def publish(
        self, actor: Principal, tenant: UUID, opening: UUID, payload: PublicationUpdate
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            advisory_lock(s, f"tenant:{tenant}")
            job = s.get(Opening, opening)
            if not job:
                raise missing()
            if payload.enabled and job.status != "active":
                raise AppError(
                    "OPENING_NOT_ACTIVE", "Only active jobs can accept public applications.", 409
                )
            row = s.scalar(select(JobPublication).where(JobPublication.opening_id == opening))
            if payload.expected_revision != (row.revision if row else 0):
                raise AppError("STALE_REVISION", "Refresh the application form before saving.", 409)
            if not row:
                row = JobPublication(id=uuid4(), tenant_id=tenant, opening_id=opening, revision=0)
                s.add(row)
            row.revision += 1
            row.enabled, row.questions, row.consent_text = (
                payload.enabled,
                [q.model_dump() for q in payload.questions],
                payload.consent_text,
            )
            audit(s, actor, tenant, "job.publication_updated", opening)
            return self.read(row)

    def catalog(
        self, publication: UUID | None = None, internal: bool = False
    ) -> list[dict[str, Any]]:
        with self.db.transaction(self.db.auth) as s:
            rows = list(
                s.scalars(text("SELECT public_job_catalog(:target)"), {"target": publication})
            )
        if internal:
            return rows
        for row in rows:
            row.pop("tenant_id", None)
            row.pop("opening_id", None)
            row["questions"] = [
                {k: q[k] for k in ("id", "label", "kind", "required", "options")}
                for q in row["questions"]
            ]
            details = row["details"]
            row["details"] = {
                k: details[k]
                for k in (
                    "location",
                    "department",
                    "employment_type",
                    "salary_min",
                    "salary_max",
                    "salary_currency",
                    "salary_period",
                    "application_deadline",
                )
                if k in details
            }
        return rows

    def apply(
        self, publication: UUID, payload: PublicApplication, content: bytes, mime: str, key: str
    ) -> dict[str, Any]:
        rows = self.catalog(publication, internal=True)
        if not rows:
            raise missing()
        job = rows[0]
        tenant, opening = UUID(job["tenant_id"]), UUID(job["opening_id"])
        validate_file(content, mime)
        digest = hashlib.sha256(content).hexdigest()
        request_hash = hashlib.sha256(key.encode()).hexdigest()
        request_fingerprint = fingerprint({"payload": payload.model_dump(), "file": digest})
        with self.db.transaction(self.db.worker, tenant) as s:
            advisory_lock(s, f"tenant:{tenant}")
            previous = s.scalar(
                select(PublicSubmission).where(
                    PublicSubmission.publication_id == publication,
                    PublicSubmission.request_hash == request_hash,
                )
            )
            if previous:
                if previous.fingerprint != request_fingerprint:
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT",
                        "This submission key was used for different details.",
                        409,
                    )
                return {"receipt": previous.id, "status": "received"}
            current = s.get(JobPublication, publication)
            active_job = s.get(Opening, opening)
            if (
                not current
                or not current.enabled
                or not active_job
                or active_job.status != "active"
            ):
                raise missing()
            if payload.form_revision != current.revision:
                raise AppError(
                    "FORM_CHANGED", "The application form changed. Refresh it before applying.", 409
                )
            try:
                grading = grade_answers(
                    [FormQuestion.model_validate(q) for q in current.questions], payload.answers
                )
            except ValueError as error:
                raise AppError("INVALID_ANSWERS", str(error), 422) from None
            recent = (
                select(PublicSubmission)
                .where(
                    PublicSubmission.publication_id == publication,
                    PublicSubmission.created_at > utcnow() - timedelta(hours=1),
                )
                .subquery()
            )
            count = s.scalar(select(func.count()).select_from(recent)) or 0
            email = str(payload.email).casefold()
            email_count = (
                s.scalar(select(func.count()).select_from(recent).where(recent.c.email == email))
                or 0
            )
            if count >= 200 or email_count >= 5:
                raise AppError(
                    "RATE_LIMITED", "Too many applications. Please try again later.", 429
                )
            # The existing pipeline scans and quarantines files before extraction.
            upload, _ = store_cv(s, tenant, opening, content, mime)
            record = PublicSubmission(
                id=uuid4(),
                tenant_id=tenant,
                publication_id=publication,
                upload_id=upload.id,
                request_hash=request_hash,
                fingerprint=request_fingerprint,
                name=payload.name,
                email=email,
                form_revision=current.revision,
                questions=current.questions,
                answers=payload.answers,
                grading=grading,
                consent_text=current.consent_text,
                consent_at=utcnow(),
                source=payload.source,
            )
            s.add(record)
            return {"receipt": record.id, "status": "received"}

    def submissions(
        self, actor: Principal, tenant: UUID, opening: UUID, limit: int, offset: int
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            if not s.get(Opening, opening):
                raise missing()
            rows = s.scalars(
                select(PublicSubmission)
                .join(CVUpload, CVUpload.id == PublicSubmission.upload_id)
                .where(CVUpload.opening_id == opening)
                .order_by(PublicSubmission.created_at.desc(), PublicSubmission.id)
                .offset(offset)
                .limit(limit)
            )
            return {
                "items": [
                    {
                        "id": r.id,
                        "name": r.name,
                        "email": r.email,
                        "answers": r.answers,
                        "questions": r.questions,
                        "grading": r.grading,
                        "source": r.source,
                        "form_revision": r.form_revision,
                        "created_at": r.created_at,
                    }
                    for r in rows
                ],
                "limit": limit,
                "offset": offset,
            }
