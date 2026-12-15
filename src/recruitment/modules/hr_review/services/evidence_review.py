import re
from datetime import date, datetime
from decimal import Decimal

from pydantic import ValidationError

from recruitment.common.models.database import Row
from recruitment.modules.cv_matching.schemas.assessment import (
    documented_months,
    minimum_accepted_months,
)
from recruitment.modules.document_processing.schemas.documents import DocumentFacts, Evidence
from recruitment.modules.document_processing.services.employment_dates import (
    recover_employment_dates,
)
from recruitment.modules.document_processing.services.processor import normalized
from recruitment.modules.hr_review.schemas.evidence_review import (
    EvidenceReview,
    ExperienceCheck,
    ExperienceKind,
    ReviewExcerpt,
)

MONTHS_PER_YEAR = 12
EXPERIENCE_DURATION = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*\+?(?:\s*[-–—]\s*\d+(?:\.\d+)?\+?)?\s*(years?|months?)\b",
    re.IGNORECASE,
)
RELEVANT_EXPERIENCE = re.compile(
    r"\b(?:working\s+|professional\s+)?experience\s+(?:in|with|using|building|developing)\b"
    r"|\b(?:years?|months?)\s+(?:of|in)\s+(?!professional\s+experience\b)[^.]{1,100}\bexperience\b",
    re.IGNORECASE,
)
OPTIONAL_REQUIREMENT = re.compile(r"\b(?:preferred|nice to have|a plus|bonus)\b", re.IGNORECASE)
CHECK_FIELDS: tuple[tuple[ExperienceKind, str, str], ...] = (
    ("total", "total_months", "minimum_months"),
    ("relevant", "relevant_months", "required_relevant_months"),
)


def _facts(data: Row) -> DocumentFacts | None:
    try:
        return DocumentFacts.model_validate(data.get("facts"))
    except ValidationError:
        return None


def _pages(data: Row) -> dict[int, str]:
    return {page["number"]: page["text"] for page in data.get("pages") or []}


def _find_page(quote: str, pages: dict[int, str]) -> int | None:
    excerpt = normalized(quote)
    return next(
        (page for page, text in pages.items() if excerpt and normalized(text).count(excerpt) == 1),
        None,
    )


def _cv_excerpt(source: Evidence, pages: dict[int, str]) -> ReviewExcerpt | None:
    if _find_page(source.quote, {source.page: pages.get(source.page, "")}) is None:
        return None
    return {"quote": source.quote, "page": source.page}


def _matches_duration(quote: str, months: int, kind: ExperienceKind) -> bool:
    duration = EXPERIENCE_DURATION.search(quote)
    if not duration or not re.search(r"\bexperience\b", quote, re.IGNORECASE):
        return False
    multiplier = MONTHS_PER_YEAR if duration[2].lower().startswith("year") else 1
    return (
        Decimal(duration[1]) * multiplier == months
        and (kind == "total" or RELEVANT_EXPERIENCE.search(quote) is not None)
        and OPTIONAL_REQUIREMENT.search(quote) is None
    )


def _experience_checks(
    context: Row, requirements: list[str], pages: dict[int, str]
) -> list[ExperienceCheck]:
    if context.get("experience") != "uncertain":
        return []
    checks: list[ExperienceCheck] = []
    for kind, actual_field, required_field in CHECK_FIELDS:
        actual, required = context.get(actual_field), context.get(required_field)
        if not isinstance(actual, int) or not isinstance(required, int):
            continue
        accepted = minimum_accepted_months(required)
        if actual >= accepted:
            continue
        quote = next(
            (text for text in requirements if _matches_duration(text, required, kind)), None
        )
        checks.append(
            {
                "kind": kind,
                "documented_months": actual,
                "required_months": required,
                "accepted_months": accepted,
                "requirement": {"quote": quote, "page": _find_page(quote, pages)}
                if quote
                else None,
            }
        )
    return checks


def _date_excerpts(
    facts: DocumentFacts | None, pages: dict[int, str], assessed_on: date
) -> list[ReviewExcerpt]:
    if facts is None:
        return []
    excerpts: list[ReviewExcerpt] = []
    resolved = recover_employment_dates(facts, pages)
    for index, employment in enumerate(resolved.employment):
        _, uncertain = documented_months(resolved, assessed_on, {index})
        if (
            uncertain
            and (excerpt := _cv_excerpt(employment.evidence, pages))
            and excerpt not in excerpts
        ):
            excerpts.append(excerpt)
    return excerpts


def evidence_review(
    context: Row, cv_data: Row, jd_data: Row, assessed_at: datetime
) -> EvidenceReview:
    cv, jd = _facts(cv_data), _facts(jd_data)
    cv_pages, jd_pages = _pages(cv_data), _pages(jd_data)
    requirements = jd.required if jd else []
    checks = _experience_checks(context, requirements, jd_pages)
    cv_role_excerpt = None
    jd_role_excerpt = None
    if context.get("role") == "uncertain":
        rationale = normalized(context.get("role_reason") or "")
        if cv:
            cv_role_excerpt = next(
                (
                    excerpt
                    for project in cv.projects
                    if normalized(project.name)
                    and normalized(project.name) in rationale
                    and (excerpt := _cv_excerpt(project.evidence, cv_pages))
                ),
                None,
            )
        if jd:
            jd_role_excerpt = next(
                (
                    ReviewExcerpt(quote=quote, page=page)
                    for quote in [*requirements, *jd.responsibilities]
                    if normalized(quote) in rationale
                    and (page := _find_page(quote, jd_pages)) is not None
                ),
                None,
            )
    return {
        "experience_checks": checks,
        "date_excerpts": _date_excerpts(cv, cv_pages, assessed_at.date()) if checks else [],
        "cv_role_excerpt": cv_role_excerpt,
        "jd_role_excerpt": jd_role_excerpt,
        "jd_page_count": max(jd_pages, default=0),
    }
