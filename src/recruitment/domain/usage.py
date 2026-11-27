from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ModelRate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    input_inr_per_million: Decimal = Field(ge=0, le=1_000_000_000, allow_inf_nan=False)
    output_inr_per_million: Decimal = Field(ge=0, le=1_000_000_000, allow_inf_nan=False)


def estimate_usage(items: list[dict[str, Any]], rates: dict[str, ModelRate]) -> dict[str, Any]:
    known = Decimal(0)
    missing = set()
    for row in items:
        rate = rates.get(row["model"])
        if row["model"] == "fake":
            cost = Decimal(0)
        elif rate:
            cost = (
                Decimal(row["input_tokens"]) * rate.input_inr_per_million
                + Decimal(row["output_tokens"]) * rate.output_inr_per_million
            ) / 1_000_000
        else:
            missing.add(row["model"])
            row["estimated_cost_inr"] = None
            continue
        known += cost
        row["estimated_cost_inr"] = str(cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
    return {
        "items": items,
        "estimated_known_cost_inr": str(known.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "cost_inr": str(known.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if not missing
        else None,
        "unpriced_models": sorted(missing),
    }
