from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from uuid import UUID

from pydantic import Field, ValidationError

from recruitment.modules.document_processing.schemas.documents import (
    Contract,
    DocumentFacts,
    Evidence,
)

ROLE_CANDIDATES = 30
FINAL_CANDIDATES = 5
REVIEW_THRESHOLD = Decimal("75.00")
EXPERIENCE_GRACE = 6
SCORE_PRECISION = Decimal("0.01")
MAX_UNRELATED_ROLE_PERCENT = 29
MIN_TRANSFERABLE_ROLE_OVERLAP = 50
MIN_CLEAR_ROLE_OVERLAP = 70
RoleAlignment = Literal["equivalent", "related", "adjacent", "unrelated", "uncertain"]


class RoleAssessment(Contract):
    revision_id: UUID
    role: RoleAlignment
    percent: int = Field(ge=0, le=100)
    rationale: str
    relevant_employment: list[int]


class RoleAssessments(Contract):
    items: list[RoleAssessment]


def role_for_matching(assessment: RoleAssessment) -> RoleAlignment:
    if assessment.role != "unrelated":
        return assessment.role
    if assessment.percent >= MIN_TRANSFERABLE_ROLE_OVERLAP and assessment.relevant_employment:
        return "related" if assessment.percent >= MIN_CLEAR_ROLE_OVERLAP else "adjacent"
    if assessment.percent <= MAX_UNRELATED_ROLE_PERCENT and not assessment.relevant_employment:
        return "unrelated"
    return "uncertain"


class ProjectAssessment(Contract):
    revision_id: UUID
    depth: Literal["concrete", "partial", "unsupported"]
    rationale: str
    project_index: int | None = Field(default=None, ge=0)
    role_percent: int | None = Field(default=None, ge=0, le=100)


class ProjectAssessments(Contract):
    items: list[ProjectAssessment]


class MatchGrade(Contract):
    score: Decimal = Field(ge=0, le=100, allow_inf_nan=False)
    depth_points: Decimal = Field(ge=0, le=30, allow_inf_nan=False)
    reason: str = Field(min_length=1, max_length=4000)
    evidence: list[Evidence] = Field(min_length=1, max_length=30)
    gaps: list[str] = Field(max_length=24)


def grade_score(value: Decimal) -> Decimal:
    return value.quantize(SCORE_PRECISION, rounding=ROUND_HALF_UP)


def enters_review(score: Decimal) -> bool:
    return grade_score(score) > REVIEW_THRESHOLD


def minimum_accepted_months(required: int) -> int:
    return max(0, required - EXPERIENCE_GRACE)


def _month(value: str) -> int:
    year, month = map(int, value.split("-"))
    return year * 12 + month - 1


def documented_months(
    facts: DocumentFacts, today: date, indices: set[int] | None = None
) -> tuple[int, bool]:
    current = today.year * 12 + today.month - 1
    months: set[int] = set()
    uncertain = False
    for index, entry in enumerate(facts.employment):
        if indices is not None and index not in indices:
            continue
        if not entry.start_month or (not entry.current and not entry.end_month):
            uncertain = True
            continue
        start = _month(entry.start_month)
        end = current if entry.current else _month(entry.end_month or entry.start_month)
        if start > end or end > current or end - start > 960:
            uncertain = True
            continue
        # Both the start and end months count as worked: Jan-Dec is twelve months.
        months.update(range(start, end + 1))
    return len(months), uncertain


def documented_experience(data: object) -> dict[str, int | bool] | None:
    if data is None:
        return None
    try:
        facts = DocumentFacts.model_validate(data)
    except ValidationError:
        return None
    if not facts.employment:
        return None
    months, uncertain = documented_months(facts, datetime.now(UTC).date())
    return {"months": months, "dates_incomplete": uncertain}


def eligible_experience(
    cv: DocumentFacts,
    jd: DocumentFacts,
    role: RoleAssessment,
    today: date,
    *,
    confirmed_total: int | None = None,
    confirmed_relevant: int | None = None,
) -> tuple[Literal["pass", "below", "uncertain"], dict[str, int | None]]:
    total, total_uncertain = documented_months(cv, today)
    relevant, relevant_uncertain = documented_months(cv, today, set(role.relevant_employment))
    if not cv.employment:
        total_uncertain = relevant_uncertain = True
    if confirmed_total is not None:
        total, total_uncertain = confirmed_total, False
    if confirmed_relevant is not None:
        relevant, relevant_uncertain = confirmed_relevant, False
    relevant = min(relevant, total) if confirmed_total is not None else relevant
    evidence = {
        "total_months": total,
        "relevant_months": relevant,
        "minimum_months": jd.minimum_months,
        "required_relevant_months": jd.relevant_months,
        "hr_confirmed_total_months": confirmed_total,
        "hr_confirmed_relevant_months": confirmed_relevant,
    }
    failures = [
        uncertain
        for actual, required, uncertain in (
            (total, jd.minimum_months, total_uncertain),
            (relevant, jd.relevant_months, relevant_uncertain),
        )
        if required is not None and actual < minimum_accepted_months(required)
    ]
    if not failures:
        return "pass", evidence
    return ("uncertain" if all(failures) else "below"), evidence
