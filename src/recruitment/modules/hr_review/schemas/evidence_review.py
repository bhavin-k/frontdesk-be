from typing import Literal, TypedDict

ExperienceKind = Literal["total", "relevant"]


class ReviewExcerpt(TypedDict):
    quote: str
    page: int | None


class ExperienceCheck(TypedDict):
    kind: ExperienceKind
    documented_months: int
    required_months: int
    accepted_months: int
    requirement: ReviewExcerpt | None


class EvidenceReview(TypedDict):
    experience_checks: list[ExperienceCheck]
    date_excerpts: list[ReviewExcerpt]
    cv_role_excerpt: ReviewExcerpt | None
    jd_role_excerpt: ReviewExcerpt | None
    jd_page_count: int
