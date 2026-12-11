import json
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select

from recruitment.common.services.persistence import (
    advisory_lock,
    existing_request,
    remember_request,
)
from recruitment.common.services.providers import Providers
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.email.models.communications import AuthoringUsage
from recruitment.modules.openings.models.authoring import (
    JobBrief,
    JobDraft,
    QuestionBrief,
    QuestionDraft,
)
from recruitment.modules.scoring.adapters.ai import StructuredAI
from recruitment.modules.scoring.adapters.ai_requests import TokenUsage


class AuthoringService:
    def __init__(self, tenants: TenancyService, providers: Providers, settings: Settings) -> None:
        self.tenants, self.providers, self.settings = tenants, providers, settings

    def generate(
        self, actor: Principal, tenant: UUID, payload: JobBrief | QuestionBrief, key: str
    ) -> dict[str, Any]:
        kind = "job_description" if isinstance(payload, JobBrief) else "interview_questions"
        with self.tenants.scope(actor, tenant) as s:
            previous = existing_request(s, tenant, kind, key, payload.model_dump())
            if previous:
                record = s.get(AuthoringUsage, previous)
                if not record:
                    raise AppError("RESULT_EXPIRED", "Generate a new draft.", 410)
                return {
                    "draft": record.result,
                    "mode": "fake" if record.model == "fake" else "real",
                }
            advisory_lock(s, f"authoring:{tenant}")
            recent = (
                s.scalar(
                    select(func.count())
                    .select_from(AuthoringUsage)
                    .where(AuthoringUsage.created_at > utcnow() - timedelta(hours=1))
                )
                or 0
            )
            if recent >= 60:
                raise AppError(
                    "AUTHORING_LIMIT",
                    "The company draft-generation limit is reached. Try later.",
                    429,
                )
            usage: list[TokenUsage] = []
            if self.settings.provider_mode == "fake":
                result = (
                    JobDraft(
                        title=payload.title,
                        description=payload.brief,
                        requirements="Review and add the job's requirements.",
                        questions=["Describe relevant work you have completed."],
                    )
                    if isinstance(payload, JobBrief)
                    else QuestionDraft(
                        questions=[
                            "Describe a relevant project.",
                            "Explain a difficult technical decision.",
                            "How did you verify your work?",
                            "Describe how you handled feedback.",
                            "What would you improve next time?",
                        ],
                        evaluation_guidance=["Use concrete examples and supporting evidence."],
                    )
                ).model_dump()
            else:
                if self.providers.client is None:
                    raise AppError(
                        "AI_NOT_CONFIGURED", "Configure the company AI provider first.", 409
                    )
                cfg = self.settings
                ai = StructuredAI(
                    self.providers.client,
                    cfg.profile_model,
                    "job-authoring-v1" if kind == "job_description" else "interview-questions-v1",
                    cfg.llm_api(),
                    cfg.llm_output_mode,
                    request_tokens=cfg.llm_request_tokens,
                    output_tokens=cfg.llm_output_tokens,
                    chat_disable_thinking=cfg.profile_chat_disable_thinking,
                )
                data = json.dumps(payload.model_dump())
                result = (
                    ai.parse(data, JobDraft, observe_usage=usage.append)
                    if kind == "job_description"
                    else ai.parse(data, QuestionDraft, observe_usage=usage.append)
                ).model_dump()
            record = AuthoringUsage(
                id=uuid4(),
                tenant_id=tenant,
                actor_id=actor.user_id,
                kind=kind,
                model="fake"
                if self.settings.provider_mode == "fake"
                else self.settings.profile_model,
                input_tokens=sum(u.input_tokens for u in usage),
                output_tokens=sum(u.output_tokens for u in usage),
                result=result,
            )
            s.add(record)
            remember_request(s, tenant, kind, key, payload.model_dump(), record.id)
            return {"draft": result, "mode": self.settings.provider_mode}
