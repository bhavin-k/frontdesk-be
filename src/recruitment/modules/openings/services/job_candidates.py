"""Searchable, paginated applications for one retained company job."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Float, String, case, cast, func, or_, select

from recruitment.common.models.application import Application
from recruitment.common.models.candidate import Candidate
from recruitment.common.models.opening import Opening
from recruitment.common.models.resume import Resume
from recruitment.common.services.persistence import missing
from recruitment.core.time import utcnow
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.careers.models.careers import PublicSubmission
from recruitment.modules.company.models.workspace import ApplicationProgress
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.email.models.phase2 import MailAttachmentUpload
from recruitment.modules.intake.models.cv_upload import CVUpload
from recruitment.modules.ranking.models.ranking import SectionRanking
from recruitment.modules.scoring.models.matching import RoleAssessment


class JobCandidateService:
    def __init__(self, tenants: TenancyService) -> None:
        self.tenants = tenants

    def list(
        self,
        actor: Principal,
        tenant: UUID,
        opening: UUID,
        *,
        q: str = "",
        stage: str = "",
        source: str = "",
        location: str = "",
        alerts: bool = False,
        min_score: float | None = None,
        min_experience: float | None = None,
        sort: Literal["name", "score", "applied", "status", "experience"] = "score",
        direction: Literal["asc", "desc"] = "desc",
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            job = s.get(Opening, opening)
            if not job:
                raise missing()
            latest_ranking = (
                select(SectionRanking.id)
                .where(SectionRanking.application_id == Application.id)
                .order_by(SectionRanking.created_at.desc(), SectionRanking.id)
                .limit(1)
                .correlate(Application)
                .scalar_subquery()
            )
            public_source = (
                select(PublicSubmission.source["utm_source"].as_string())
                .where(PublicSubmission.upload_id == Resume.upload_id)
                .order_by(PublicSubmission.created_at, PublicSubmission.id)
                .limit(1)
                .correlate(Resume)
                .scalar_subquery()
            )
            public_exists = (
                select(PublicSubmission.id)
                .where(PublicSubmission.upload_id == Resume.upload_id)
                .correlate(Resume)
                .exists()
            )
            email_exists = (
                select(MailAttachmentUpload.id)
                .where(MailAttachmentUpload.upload_id == Resume.upload_id)
                .correlate(Resume)
                .exists()
            )
            source_value = case(
                (public_exists, func.coalesce(func.nullif(public_source, ""), "careers")),
                (email_exists, "email"),
                else_="upload_or_other",
            )
            stage_value = case(
                (
                    Application.rejected_at.is_not(None),
                    case((ApplicationProgress.stage == "withdrawn", "withdrawn"), else_="rejected"),
                ),
                (
                    (Application.status == "shortlisted")
                    & or_(
                        ApplicationProgress.stage.is_(None),
                        ApplicationProgress.stage.in_(["review", "rejected", "withdrawn"]),
                    ),
                    "shortlisted",
                ),
                else_=func.coalesce(ApplicationProgress.stage, "review"),
            )
            valid_ranking = (
                (SectionRanking.state == "completed")
                & (SectionRanking.snapshot["mode"].as_string() == "real")
                & (SectionRanking.snapshot["job"]["revision"].as_integer() == job.revision)
                & (SectionRanking.snapshot["resume_version"].as_integer() == Resume.version)
            )
            score = case((valid_ranking, SectionRanking.result["score"].as_float()), else_=None)
            experience = cast(Candidate.profile["total_experience_years"].as_string(), Float)
            place = func.coalesce(Candidate.profile["location"].as_string(), "")
            alert = or_(
                CVUpload.review_reason.is_not(None),
                CVUpload.status.in_(["failed", "needs_review"]),
                RoleAssessment.provisional.is_(True),
                SectionRanking.state.in_(["failed", "dead_letter"]),
                SectionRanking.result["provisional"].as_boolean().is_(True),
            )
            base = (
                select(
                    Application,
                    Candidate,
                    Resume,
                    CVUpload,
                    ApplicationProgress,
                    SectionRanking.state,
                    SectionRanking.snapshot["mode"].as_string(),
                    stage_value.label("stage"),
                    source_value.label("source"),
                    score.label("score"),
                    alert.label("alert"),
                )
                .join(Candidate, Candidate.id == Application.candidate_id)
                .outerjoin(Resume, Resume.id == Application.current_resume_id)
                .outerjoin(CVUpload, CVUpload.id == Resume.upload_id)
                .outerjoin(
                    ApplicationProgress, ApplicationProgress.application_id == Application.id
                )
                .outerjoin(SectionRanking, SectionRanking.id == latest_ranking)
                .outerjoin(
                    RoleAssessment,
                    (RoleAssessment.evaluation_id == Application.latest_evaluation_id)
                    & (RoleAssessment.opening_id == Application.opening_id),
                )
                .where(
                    Application.opening_id == opening, Application.retention_expires_at > utcnow()
                )
            )
            if q.strip():
                pattern = q.strip().lower()
                base = base.where(
                    or_(
                        func.lower(Candidate.profile["name"].as_string()).contains(
                            pattern, autoescape=True
                        ),
                        func.lower(Candidate.profile["email"].as_string()).contains(
                            pattern, autoescape=True
                        ),
                        func.lower(cast(Candidate.profile["skills"], String)).contains(
                            pattern, autoescape=True
                        ),
                        func.lower(cast(Candidate.profile["technologies"], String)).contains(
                            pattern, autoescape=True
                        ),
                    )
                )
            if stage:
                base = base.where(stage_value == stage)
            if source:
                base = base.where(func.lower(source_value) == source.lower())
            if location.strip():
                base = base.where(
                    func.lower(place).contains(location.strip().lower(), autoescape=True)
                )
            if alerts:
                base = base.where(alert.is_(True))
            if min_score is not None:
                base = base.where(score >= min_score)
            if min_experience is not None:
                base = base.where(experience >= min_experience)
            total = s.scalar(select(func.count()).select_from(base.subquery())) or 0
            order = {
                "name": func.lower(Candidate.profile["name"].as_string()),
                "score": score,
                "applied": Application.created_at,
                "status": stage_value,
                "experience": experience,
            }[sort]
            order = order.asc().nulls_last() if direction == "asc" else order.desc().nulls_last()
            items = []
            for (
                app,
                person,
                resume,
                upload,
                progress,
                ranking_state,
                ranking_mode,
                stage_name,
                source_name,
                grade,
                warning,
            ) in s.execute(base.order_by(order, Application.id).limit(limit).offset(offset)):
                profile = person.profile
                items.append(
                    {
                        "id": app.id,
                        "candidate_id": person.id,
                        "candidate_name": profile.get("name"),
                        "email": profile.get("email"),
                        "opening_id": opening,
                        "opening_title": job.title,
                        "stage": stage_name,
                        "status": app.status,
                        "revision": progress.revision if progress else 0,
                        "score": grade,
                        "ranking_state": ranking_state,
                        "ranking_mode": ranking_mode,
                        "alert": bool(warning),
                        "review_reason": upload.review_reason if upload else None,
                        "source": source_name,
                        "created_at": app.created_at,
                        "updated_at": app.last_activity_at,
                        "experience": profile.get("total_experience_years"),
                        "location": profile.get("location"),
                        "skills": list(
                            dict.fromkeys(
                                [*profile.get("skills", []), *profile.get("technologies", [])]
                            )
                        )[:100],
                        "upload_id": resume.upload_id if resume else None,
                    }
                )
            return {"items": items, "total": total, "limit": limit, "offset": offset}
