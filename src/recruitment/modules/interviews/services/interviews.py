from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from recruitment.common.models.application import Application
from recruitment.common.models.candidate import Candidate
from recruitment.common.models.opening import Opening
from recruitment.common.models.tenant_member import Member
from recruitment.common.services.persistence import (
    advisory_lock,
    existing_request,
    missing,
    remember_request,
)
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.company.services.workspace import audit
from recruitment.modules.interviews.models.interviews import (
    AgentPreferences,
    CompanyInterview,
    InterviewScorecard,
)
from recruitment.modules.interviews.models.interviews_rules import (
    InterviewAction,
    InterviewCreate,
    InterviewPreferences,
    ScorecardCreate,
)


class InterviewService:
    def __init__(self, tenants: TenancyService) -> None:
        self.tenants = tenants

    @staticmethod
    def read(row: CompanyInterview) -> dict[str, Any]:
        return {
            key: getattr(row, key)
            for key in (
                "id",
                "application_id",
                "interviewer_id",
                "starts_at",
                "ends_at",
                "mode",
                "location",
                "questions",
                "status",
                "revision",
            )
        }

    @staticmethod
    def preferences_in(s: Session) -> dict[str, Any]:
        row = s.scalar(select(AgentPreferences))
        return (
            {"revision": row.revision, **row.preferences}
            if row
            else {
                "revision": 0,
                "interviewer_name": "Hiring team",
                "language": "en-IN",
                "duration_minutes": 30,
                "start_hour": 9,
                "end_hour": 18,
                "weekdays": [0, 1, 2, 3, 4],
                "introduction": "",
            }
        )

    def preferences(
        self, actor: Principal, tenant: UUID, payload: InterviewPreferences | None = None
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            if payload:
                advisory_lock(s, f"interviews:{tenant}")
                row = s.scalar(select(AgentPreferences))
                if (row.revision if row else 0) != payload.expected_revision:
                    raise AppError("STALE_REVISION", "Refresh settings before saving.", 409)
                values = payload.model_dump(exclude={"expected_revision"})
                if row:
                    row.preferences, row.revision = values, row.revision + 1
                else:
                    s.add(
                        AgentPreferences(
                            id=uuid4(), tenant_id=tenant, preferences=values, revision=1
                        )
                    )
                audit(s, actor, tenant, "interview.preferences", tenant)
                s.flush()
            return {
                **self.preferences_in(s),
                "timezone": "Asia/Kolkata",
                "ai_calls_available": False,
            }

    def validate_booking(
        self,
        s: Session,
        app: Application,
        interviewer: UUID,
        start: datetime,
        end: datetime,
        exclude: UUID | None = None,
    ) -> None:
        if app.rejected_at:
            raise AppError(
                "APPLICATION_INACTIVE", "Reopen this application before scheduling.", 409
            )
        if start <= utcnow() or start > utcnow() + timedelta(days=180):
            raise AppError("INVALID_INTERVIEW_TIME", "Choose a future time within 180 days.", 422)
        member = s.scalar(select(Member).where(Member.user_id == interviewer))
        if not member or member.role == "viewer":
            raise AppError(
                "INVALID_INTERVIEWER", "Choose a current recruiter, manager or administrator.", 422
            )
        local_start, local_end = (
            start.astimezone(ZoneInfo("Asia/Kolkata")),
            end.astimezone(ZoneInfo("Asia/Kolkata")),
        )
        preferences = self.preferences_in(s)
        if (
            local_start.weekday() not in preferences["weekdays"]
            or local_start.date() != local_end.date()
            or local_start.hour < preferences["start_hour"]
            or local_end.hour * 60 + local_end.minute > preferences["end_hour"] * 60
        ):
            raise AppError(
                "OUTSIDE_INTERVIEW_WINDOW",
                "Choose a time within company interview hours (IST).",
                422,
            )
        query = (
            select(CompanyInterview.id)
            .join(Application, Application.id == CompanyInterview.application_id)
            .where(
                CompanyInterview.status == "scheduled",
                CompanyInterview.starts_at < end,
                CompanyInterview.ends_at > start,
                or_(
                    CompanyInterview.interviewer_id == interviewer,
                    Application.candidate_id == app.candidate_id,
                ),
            )
        )
        if exclude:
            query = query.where(CompanyInterview.id != exclude)
        if s.scalar(query.limit(1)):
            raise AppError(
                "INTERVIEW_CONFLICT",
                "The interviewer or candidate already has a booking at this time.",
                409,
            )

    def list(self, actor: Principal, tenant: UUID, limit: int, offset: int) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            names = {
                r.user_id: r.name
                for r in s.execute(text("SELECT * FROM company_member_directory()"))
            }
            rows = s.execute(
                select(CompanyInterview, Candidate, Opening)
                .join(Application, Application.id == CompanyInterview.application_id)
                .join(Candidate, Candidate.id == Application.candidate_id)
                .join(Opening, Opening.id == Application.opening_id)
                .order_by(CompanyInterview.starts_at.desc(), CompanyInterview.id)
                .limit(limit)
                .offset(offset)
            )
            return {
                "items": [
                    {
                        **self.read(row),
                        "candidate_name": person.profile.get("name"),
                        "candidate_id": person.id,
                        "opening_title": job.title,
                        "interviewer_name": names.get(row.interviewer_id, "Former team member"),
                    }
                    for row, person, job in rows
                ],
                "limit": limit,
                "offset": offset,
            }

    def create(
        self, actor: Principal, tenant: UUID, payload: InterviewCreate, key: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            previous = existing_request(
                s, tenant, "interview", key, payload.model_dump(mode="json")
            )
            if previous:
                row = s.get(CompanyInterview, previous)
                if not row:
                    raise missing()
                return self.read(row)
            advisory_lock(s, f"interviews:{tenant}")
            app = s.get(Application, payload.application_id)
            if not app:
                raise missing()
            self.validate_booking(
                s, app, payload.interviewer_id, payload.starts_at, payload.ends_at()
            )
            row = CompanyInterview(
                id=uuid4(),
                tenant_id=tenant,
                application_id=app.id,
                interviewer_id=payload.interviewer_id,
                starts_at=payload.starts_at,
                ends_at=payload.ends_at(),
                mode=payload.mode,
                location=payload.location,
                questions=payload.questions,
                status="scheduled",
                revision=1,
            )
            s.add(row)
            remember_request(s, tenant, "interview", key, payload.model_dump(mode="json"), row.id)
            audit(s, actor, tenant, "interview.scheduled", row.id)
            return self.read(row)

    def action(
        self, actor: Principal, tenant: UUID, id: UUID, payload: InterviewAction, key: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            previous = existing_request(
                s, tenant, f"interview:{id}", key, payload.model_dump(mode="json")
            )
            advisory_lock(s, f"interviews:{tenant}")
            row = s.get(CompanyInterview, id)
            if not row:
                raise missing()
            if previous:
                return self.read(row)
            if row.revision != payload.expected_revision or row.status != "scheduled":
                raise AppError("STALE_REVISION", "Refresh this interview before updating it.", 409)
            before = {"starts_at": row.starts_at.isoformat(), "ends_at": row.ends_at.isoformat()}
            if payload.action == "reschedule":
                assert payload.starts_at is not None
                app = s.get(Application, row.application_id)
                if not app:
                    raise missing()
                end = payload.starts_at + timedelta(minutes=payload.duration_minutes)
                self.validate_booking(s, app, row.interviewer_id, payload.starts_at, end, row.id)
                row.starts_at, row.ends_at = payload.starts_at, end
            else:
                if payload.action in {"complete", "no_show"} and row.starts_at > utcnow():
                    raise AppError(
                        "INTERVIEW_NOT_STARTED", "Wait until the scheduled interview time.", 409
                    )
                row.status = {"complete": "completed", "cancel": "cancelled", "no_show": "no_show"}[
                    payload.action
                ]
            row.revision += 1
            audit(
                s,
                actor,
                tenant,
                f"interview.{payload.action}",
                row.id,
                {"reason": payload.reason, "before": before},
            )
            remember_request(
                s, tenant, f"interview:{id}", key, payload.model_dump(mode="json"), row.id
            )
            return self.read(row)

    def scorecards(
        self,
        actor: Principal,
        tenant: UUID,
        id: UUID,
        payload: ScorecardCreate | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            interview = s.get(CompanyInterview, id)
            if not interview:
                raise missing()
            if payload:
                previous = existing_request(s, tenant, f"scorecard:{id}", key, payload.model_dump())
                member = s.scalar(select(Member).where(Member.user_id == actor.user_id))
                if actor.user_id != interview.interviewer_id and (
                    not member or member.role not in {"admin", "manager"}
                ):
                    raise AppError(
                        "SCORECARD_FORBIDDEN",
                        "Only the assigned interviewer or a manager may submit a scorecard.",
                        403,
                    )
                if interview.status != "completed":
                    raise AppError(
                        "INTERVIEW_INCOMPLETE",
                        "Complete the interview before submitting a scorecard.",
                        409,
                    )
                if not previous:
                    if s.scalar(
                        select(InterviewScorecard.id).where(
                            InterviewScorecard.interview_id == id,
                            InterviewScorecard.author_id == actor.user_id,
                        )
                    ):
                        raise AppError(
                            "SCORECARD_EXISTS", "Your submitted scorecard is immutable.", 409
                        )
                    row = InterviewScorecard(
                        id=uuid4(),
                        tenant_id=tenant,
                        interview_id=id,
                        author_id=actor.user_id,
                        criteria=[item.model_dump() for item in payload.criteria],
                        recommendation=payload.recommendation,
                        summary=payload.summary,
                    )
                    s.add(row)
                    remember_request(
                        s, tenant, f"scorecard:{id}", key, payload.model_dump(), row.id
                    )
                    audit(s, actor, tenant, "scorecard.submitted", row.id)
                    s.flush()
            rows = s.scalars(
                select(InterviewScorecard)
                .where(InterviewScorecard.interview_id == id)
                .order_by(InterviewScorecard.created_at)
            )
            return {
                "items": [
                    {
                        "id": r.id,
                        "author_id": r.author_id,
                        "criteria": r.criteria,
                        "recommendation": r.recommendation,
                        "summary": r.summary,
                        "score": round(sum(item["rating"] for item in r.criteria) / 15 * 100, 1),
                        "created_at": r.created_at,
                    }
                    for r in rows
                ]
            }
