from decimal import Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter
from sqlalchemy import case, func, select

from recruitment.common.api.services import Services
from recruitment.common.models.usage import estimate_usage
from recruitment.core.time import utcnow
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.company.routes.workspace import Limit, Offset
from recruitment.modules.email.models.communications import AuthoringUsage, OutgoingNotification
from recruitment.modules.intake.routes.recruitment import RequestKey
from recruitment.modules.openings.models.authoring import JobBrief, QuestionBrief
from recruitment.modules.openings.services.authoring import AuthoringService
from recruitment.modules.ranking.models.ranking import SectionRanking

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Company services"])


@router.post("/authoring/job-description")
def job_draft(
    tenant_id: UUID, payload: JobBrief, key: RequestKey, actor: Actor, services: Services
) -> dict[str, Any]:
    return AuthoringService(
        services.tenants, services.recruitment.providers, services.recruitment.settings
    ).generate(actor, tenant_id, payload, key)


@router.post("/authoring/interview-questions")
def question_draft(
    tenant_id: UUID, payload: QuestionBrief, key: RequestKey, actor: Actor, services: Services
) -> dict[str, Any]:
    return AuthoringService(
        services.tenants, services.recruitment.providers, services.recruitment.settings
    ).generate(actor, tenant_id, payload, key)


@router.get("/company-services")
def status(tenant_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    cfg = services.recruitment.settings
    with services.tenants.scope(actor, tenant_id):
        return {
            "country": "IN",
            "timezone": "Asia/Kolkata",
            "currency": "INR",
            "commercial_billing": False,
            "email": {"provider": "composio", "configured": bool(cfg.composio_api_key)},
            "ai": {"configured": bool(cfg.llm_key()), "mode": cfg.provider_mode},
            "telephony": {"configured": False},
            "video": {"configured": False},
            "whatsapp": {"configured": False},
        }


@router.get("/usage")
def usage(tenant_id: UUID, actor: Actor, services: Services) -> dict[str, Any]:
    cfg = services.recruitment.settings
    start = (
        utcnow()
        .astimezone(ZoneInfo("Asia/Kolkata"))
        .replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    )
    with services.tenants.scope(actor, tenant_id) as s:
        rows = list(
            s.execute(
                select(
                    AuthoringUsage.kind,
                    AuthoringUsage.model,
                    func.count(),
                    func.sum(AuthoringUsage.input_tokens),
                    func.sum(AuthoringUsage.output_tokens),
                )
                .where(AuthoringUsage.created_at >= start)
                .group_by(AuthoringUsage.kind, AuthoringUsage.model)
            )
        )
        model = case(
            (SectionRanking.snapshot["mode"].as_string() == "fake", "fake"),
            else_=SectionRanking.snapshot["model"].as_string(),
        )
        ranking_rows = s.execute(
            select(
                model,
                func.count(),
                func.sum(SectionRanking.input_tokens),
                func.sum(SectionRanking.output_tokens),
            )
            .where(SectionRanking.created_at >= start, SectionRanking.state == "completed")
            .group_by(model)
        )
        items = [
            {
                "kind": kind,
                "model": name,
                "requests": count,
                "input_tokens": inputs,
                "output_tokens": outputs,
            }
            for kind, name, count, inputs, outputs in rows
        ]
        items.extend(
            {
                "kind": "section_ranking",
                "model": name,
                "requests": count,
                "input_tokens": inputs,
                "output_tokens": outputs,
            }
            for name, count, inputs, outputs in ranking_rows
        )
        estimates = estimate_usage(items, cfg.usage_rates_inr)
        return {
            "scope": "retained_authoring_and_completed_section_rankings",
            "currency": "INR",
            "period_start": start,
            "timezone": "Asia/Kolkata",
            **estimates,
            "budget_inr": str(cfg.usage_monthly_budget_inr)
            if cfg.usage_monthly_budget_inr
            else None,
            "known_usage_over_budget": cfg.usage_monthly_budget_inr is not None
            and Decimal(estimates["estimated_known_cost_inr"]) >= cfg.usage_monthly_budget_inr,
            "rate_basis": "current_operator_configured_rates",
            "hard_spending_limit": False,
        }


@router.get("/notifications")
def notifications(
    tenant_id: UUID, actor: Actor, services: Services, limit: Limit = 20, offset: Offset = 0
) -> dict[str, Any]:
    with services.tenants.scope(actor, tenant_id) as s:
        rows = s.scalars(
            select(OutgoingNotification)
            .order_by(OutgoingNotification.created_at.desc(), OutgoingNotification.id)
            .offset(offset)
            .limit(limit)
        )
        return {
            "items": [
                {
                    "id": r.id,
                    "recipient": r.recipient,
                    "subject": r.subject,
                    "state": r.state,
                    "error_code": r.error_code,
                    "sent_at": r.sent_at,
                    "created_at": r.created_at,
                }
                for r in rows
            ],
            "limit": limit,
            "offset": offset,
        }
