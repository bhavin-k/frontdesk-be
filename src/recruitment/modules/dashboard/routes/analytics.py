from datetime import timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import case, func, select

from recruitment.common.api.services import Services
from recruitment.common.models.application import Application
from recruitment.common.models.opening import Opening
from recruitment.core.time import utcnow
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.careers.models.careers import PublicSubmission
from recruitment.modules.company.models.workspace import ApplicationProgress
from recruitment.modules.intake.models.cv_upload import CVUpload
from recruitment.modules.interviews.models.interviews import CompanyInterview

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Hiring analytics"])


@router.get("/hiring-analytics")
def analytics(
    tenant_id: UUID,
    actor: Actor,
    services: Services,
    days: Annotated[int, Query(ge=7, le=365)] = 30,
) -> dict[str, Any]:
    with services.tenants.scope(actor, tenant_id) as s:
        stage = case(
            (
                Application.rejected_at.is_not(None),
                case((ApplicationProgress.stage == "withdrawn", "withdrawn"), else_="rejected"),
            ),
            (
                (Application.status == "shortlisted")
                & ApplicationProgress.stage.in_(["review", "rejected", "withdrawn"]),
                "shortlisted",
            ),
            (ApplicationProgress.stage.is_not(None), ApplicationProgress.stage),
            (Application.status == "shortlisted", "shortlisted"),
            else_="review",
        )
        stage_rows = s.execute(
            select(stage.label("stage"), func.count())
            .select_from(Application)
            .outerjoin(ApplicationProgress, ApplicationProgress.application_id == Application.id)
            .group_by(stage)
        )
        distribution = [{"stage": name, "count": count} for name, count in stage_rows]
        jobs = s.execute(
            select(Opening.id, Opening.title, func.count(Application.id))
            .outerjoin(Application, Application.opening_id == Opening.id)
            .group_by(Opening.id, Opening.title)
            .order_by(func.count(Application.id).desc(), Opening.id)
            .limit(100)
        )
        since = utcnow() - timedelta(days=days)
        day = func.date_trunc("day", func.timezone("Asia/Kolkata", CVUpload.created_at))
        daily = s.execute(
            select(day, func.count())
            .where(CVUpload.created_at >= since)
            .group_by(day)
            .order_by(day)
        )
        source = func.coalesce(
            func.nullif(PublicSubmission.source["utm_source"].as_string(), ""), "direct"
        )
        sources = s.execute(
            select(source, func.count())
            .where(PublicSubmission.created_at >= since)
            .group_by(source)
            .order_by(func.count().desc())
            .limit(100)
        )
        interviews = s.execute(
            select(CompanyInterview.status, func.count()).group_by(CompanyInterview.status)
        )
        return {
            "timezone": "Asia/Kolkata",
            "days": days,
            "generated_at": utcnow(),
            "application_total": sum(row["count"] for row in distribution),
            "stages": distribution,
            "openings": [
                {"id": id, "title": title, "applications": count} for id, title, count in jobs
            ],
            "daily_uploads": [
                {"day": date.date().isoformat(), "count": count} for date, count in daily
            ],
            "public_sources": [{"source": name, "count": count} for name, count in sources],
            "interviews": [{"status": status, "count": count} for status, count in interviews],
        }
