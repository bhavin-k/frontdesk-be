from typing import Annotated, Literal
from uuid import UUID

from fastapi import Query

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.common.services.observability import annotate
from recruitment.modules.bulk_intake.services.job_tracing import trace_recruiter_action
from recruitment.modules.hr_review.schemas.decision import DecideMatch
from recruitment.modules.hr_review.services.review import ScoreBand


def matches(
    hr: HR,
    feature: Feature,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    mode: Literal["pending", "history", "uncertain"] = "pending",
    sort: Literal["score", "date"] = "score",
    direction: Literal["asc", "desc"] = "desc",
    jd: UUID | None = None,
    cv: UUID | None = None,
    run: UUID | None = None,
    score_band: ScoreBand | None = None,
) -> Row:
    return feature.review.matches_page(
        hr.tenant_id,
        limit,
        offset,
        mode=mode,
        sort=sort,
        direction=direction,
        jd=jd,
        cv=cv,
        run=run,
        score_band=score_band,
    )


def details(cv: UUID, jd: UUID, hr: HR, feature: Feature) -> Row:
    return feature.review.details(hr.tenant_id, cv, jd)


def decide(cv: UUID, jd: UUID, payload: DecideMatch, hr: HR, feature: Feature) -> Row:
    with trace_recruiter_action(
        feature.telemetry,
        "phase2.record_review_decision",
        hr.tenant_id,
        cv,
        input_fields={"decision": payload.decision, "manual_review": payload.manual_review},
    ) as observation:
        result = feature.review.decide(hr, cv, jd, payload)
        annotate(observation, output={"recorded": True})
        return result
