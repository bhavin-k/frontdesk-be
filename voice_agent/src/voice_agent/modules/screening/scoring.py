"""Calculate screening scores from the complete question set."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

PRECISION = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class ScreeningScores:
    """Scores out of 100, with the assessed-answer mean available for review."""

    overall: Decimal | None
    technical: Decimal | None
    general: Decimal | None
    scored_answer_average: Decimal | None


def _mean(scores: list[Decimal | None]) -> Decimal | None:
    if not scores:
        return None
    total = sum((score for score in scores if score is not None), Decimal(0))
    return (total / len(scores)).quantize(PRECISION, rounding=ROUND_HALF_UP)


def calculate_scores(items: Iterable[tuple[str, Decimal | None]]) -> ScreeningScores:
    """Count every scheduled question in its category, including unscored items."""
    by_category: dict[str, list[Decimal | None]] = {"technical": [], "general": []}
    for category, score in items:
        by_category[category].append(score)
    technical = by_category["technical"]
    general = by_category["general"]
    combined = technical + general
    return ScreeningScores(
        overall=_mean(combined),
        technical=_mean(technical),
        general=_mean(general),
        scored_answer_average=_mean([score for score in combined if score is not None]),
    )
