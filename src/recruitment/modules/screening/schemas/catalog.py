from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from recruitment.common.models.pagination import PageQuery

type CallResult = Literal[
    "completed",
    "another_time",
    "declined",
    "asked_hr",
    "wrong_person",
    "candidate_side",
    "cut_off",
    "silent",
    "time_up",
    "ended_early",
    "no_answer",
    "voicemail",
    "failed",
]


class CallFilters(BaseModel):
    """Pick finished calls by age, and the latest per candidate unless every call is wanted."""

    days: int | None = Field(default=None, ge=1, le=365)
    every_call: bool = False


class CallInsightsQuery(CallFilters):
    opening: UUID | None = None


class ScreeningCatalogQuery(PageQuery, CallFilters):
    result: CallResult | None = None
    opening: UUID | None = None
    q: str = Field(default="", max_length=120)
    status: Literal["completed", "attention", "in_progress"] | None = None
    sort: Literal["date", "score", "name"] = "date"
