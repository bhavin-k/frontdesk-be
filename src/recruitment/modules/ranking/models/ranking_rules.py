from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import Field, StrictInt, model_validator

from recruitment.common.models.contracts import StrictAIModel, StrictModel
from recruitment.core.errors import ProviderError

Section = Literal[
    "experience",
    "core_skills",
    "preferred_skills",
    "career_consistency",
    "education",
    "stability",
    "impact_projects",
    "holistic",
]
SECTIONS = (
    "experience",
    "core_skills",
    "preferred_skills",
    "career_consistency",
    "education",
    "stability",
    "impact_projects",
    "holistic",
)
DEFAULT_WEIGHTS = dict(zip(SECTIONS, (25, 35, 10, 0, 5, 0, 15, 10), strict=True))
RANKING_PROMPT = "section-ranking-v1"


class RubricUpdate(StrictModel):
    expected_version: int = Field(ge=0)
    weights: dict[str, StrictInt]

    @model_validator(mode="after")
    def valid(self) -> "RubricUpdate":
        if (
            set(self.weights) != set(SECTIONS)
            or any(type(v) is not int or not 0 <= v <= 100 for v in self.weights.values())
            or sum(self.weights.values()) != 100
        ):
            raise ValueError("Supply all eight section weights, totaling 100.")
        return self


class SectionGrade(StrictAIModel):
    section: Section
    rating: int | None = Field(ge=0, le=5)
    reason: str = Field(min_length=1, max_length=1200)
    evidence_ids: list[str] = Field(max_length=6)


class RankingGrades(StrictAIModel):
    sections: list[SectionGrade] = Field(min_length=8, max_length=8)

    @model_validator(mode="after")
    def complete(self) -> "RankingGrades":
        if {row.section for row in self.sections} != set(SECTIONS):
            raise ValueError("Assess each section once.")
        return self


def source_segments(pages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    sources: dict[str, dict[str, Any]] = {}
    for index, page in enumerate(pages):
        raw = str(page.get("text", ""))
        for start in range(0, len(raw), 800):
            quote = raw[start : start + 800]
            if quote.strip():
                sources[f"e{len(sources) + 1}"] = {
                    "page": page.get("number") or index + 1,
                    "start": start,
                    "end": start + len(quote),
                    "quote": quote,
                }
    return sources


def calculate_ranking(
    grades: RankingGrades, weights: dict[str, int], sources: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    RubricUpdate(expected_version=0, weights=weights)
    assessed = sum(weights[row.section] for row in grades.sections if row.rating is not None)
    total = Decimal(0)
    rows = []
    for row in grades.sections:
        if any(id not in sources for id in row.evidence_ids) or (
            row.rating is not None and not row.evidence_ids
        ):
            raise ProviderError("INVALID_RANKING_EVIDENCE")
        effective = (
            Decimal(weights[row.section]) * 100 / assessed
            if assessed and row.rating is not None
            else Decimal(0)
        )
        contribution = effective * Decimal(row.rating or 0) / 5
        total += contribution
        rows.append(
            {
                "section": row.section,
                "rating": row.rating,
                "reason": row.reason,
                "configured_weight": weights[row.section],
                "effective_weight": float(effective),
                "contribution": float(contribution),
                "evidence": [sources[id] for id in dict.fromkeys(row.evidence_ids)],
            }
        )
    return {
        "policy_version": "eight-sections-v1",
        "score": float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if assessed
        else None,
        "assessed_weight": assessed,
        "provisional": assessed < 100,
        "sections": rows,
    }
