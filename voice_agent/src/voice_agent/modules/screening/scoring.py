"""Calculate screening scores from the complete question set."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

PRECISION = Decimal("0.01")
# A score stands for the screening only when at least half its questions were assessed.
MIN_ASSESSED_SHARE = Decimal("0.5")


@dataclass(frozen=True, slots=True)
class ScreeningScores:
    """Scores out of 100, with the assessed-answer mean available for review."""

    overall: Decimal | None
    technical: Decimal | None
    general: Decimal | None
    scored_answer_average: Decimal | None


def _mean(scores: list[Decimal | None], total: int) -> Decimal | None:
    if not scores or len(scores) < total * MIN_ASSESSED_SHARE:
        return None
    assessed = sum((score for score in scores if score is not None), Decimal(0))
    return (assessed / len(scores)).quantize(PRECISION, rounding=ROUND_HALF_UP)


def calculate_scores(items: Iterable[tuple[str, Decimal | None, bool]]) -> ScreeningScores:
    """Count unanswered questions as zero and leave answers awaiting review out of the mean.

    Each item is (category, score, needs_review); a review item has no assessment yet.
    """
    assessed: dict[str, list[Decimal | None]] = {"technical": [], "general": []}
    totals = {"technical": 0, "general": 0}
    for category, score, needs_review in items:
        totals[category] += 1
        if not needs_review:
            assessed[category].append(score)
    technical, general = assessed["technical"], assessed["general"]
    combined = technical + general
    return ScreeningScores(
        overall=_mean(combined, sum(totals.values())),
        technical=_mean(technical, totals["technical"]),
        general=_mean(general, totals["general"]),
        scored_answer_average=_mean([score for score in combined if score is not None], 0),
    )
