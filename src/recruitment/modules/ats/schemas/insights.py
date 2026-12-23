from typing import Literal

from pydantic import Field

from recruitment.modules.document_processing.schemas.documents import Contract


class InsightAction(Contract):
    destination: Literal[
        "review",
        "shortlisted",
        "waiting",
        "scheduled",
        "screening_review",
        "interview",
        "intake",
        "openings",
    ]
    text: str = Field(min_length=1, max_length=240)


class HiringBriefing(Contract):
    summary: str = Field(min_length=1, max_length=600)
    actions: list[InsightAction] = Field(min_length=1, max_length=3)
