"""Read-only, application-scoped candidate interview and screening context."""

from typing import Any
from uuid import UUID

from sqlalchemy import func, select

from recruitment.common.models.application import Application
from recruitment.common.models.candidate import Candidate
from recruitment.common.models.opening import Opening
from recruitment.common.models.resume import Resume
from recruitment.common.services.persistence import missing
from recruitment.core.time import utcnow
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.interviews.models.interviews import CompanyInterview, InterviewScorecard
from recruitment.modules.interviews.services.interviews import InterviewService
from recruitment.modules.screening.models.screening import ScreeningRequest


class CandidateDetailService:
    def __init__(self, tenants: TenancyService) -> None:
        self.tenants = tenants

    def read(
        self, actor: Principal, tenant: UUID, candidate: UUID, application: UUID | None
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            if not s.get(Candidate, candidate):
                raise missing()
            retained = (
                Application.candidate_id == candidate,
                Application.retention_expires_at > utcnow(),
            )
            total = s.scalar(select(func.count(Application.id)).where(*retained)) or 0
            active = (
                s.scalar(
                    select(func.count(Application.id)).where(
                        *retained, Application.rejected_at.is_(None)
                    )
                )
                or 0
            )
            result: dict[str, Any] = {
                "application_id": application,
                "job_revision": None,
                "resume_version": None,
                "application_count": total,
                "active_application_count": active,
                "questions": [],
                "interviews": [],
                "screenings": [],
                "interviews_has_more": False,
                "screenings_has_more": False,
                "capabilities": {"ai_phone": False, "video_recording": False},
            }
            if application is None:
                return result
            app = s.scalar(select(Application).where(Application.id == application, *retained))
            if not app:
                raise missing()
            opening = s.get(Opening, app.opening_id)
            resume = s.get(Resume, app.current_resume_id) if app.current_resume_id else None
            result["job_revision"] = opening.revision if opening else None
            result["resume_version"] = resume.version if resume else None
            result["questions"] = opening.questions if opening else []
            interviews = list(
                s.scalars(
                    select(CompanyInterview)
                    .where(CompanyInterview.application_id == app.id)
                    .order_by(CompanyInterview.starts_at.desc(), CompanyInterview.id)
                    .limit(101)
                )
            )
            result["interviews_has_more"] = len(interviews) > 100
            cards: dict[UUID, list[dict[str, Any]]] = {}
            if interviews:
                for card in s.scalars(
                    select(InterviewScorecard)
                    .where(InterviewScorecard.interview_id.in_([i.id for i in interviews[:100]]))
                    .order_by(InterviewScorecard.created_at, InterviewScorecard.id)
                ):
                    cards.setdefault(card.interview_id, []).append(
                        {
                            "id": card.id,
                            "summary": card.summary,
                            "recommendation": card.recommendation,
                            "criteria": card.criteria,
                            "created_at": card.created_at,
                        }
                    )
            result["interviews"] = [
                {**InterviewService.read(row), "scorecards": cards.get(row.id, [])}
                for row in interviews[:100]
            ]
            screening = list(
                s.scalars(
                    select(ScreeningRequest)
                    .where(ScreeningRequest.application_id == app.id)
                    .order_by(ScreeningRequest.created_at.desc(), ScreeningRequest.id)
                    .limit(51)
                )
            )
            result["screenings_has_more"] = len(screening) > 50
            result["screenings"] = [
                {
                    "id": row.id,
                    "status": row.status,
                    "reason": row.reason,
                    "created_at": row.created_at,
                    "first_sent_at": row.first_sent_at,
                }
                for row in screening[:50]
            ]
            return result
