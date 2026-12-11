from typing import Literal

from pydantic import Field

from recruitment.modules.document_processing.schemas.documents import Contract


class DecideMatch(Contract):
    decision: Literal["accept", "reject"]
    reason: str = Field(min_length=1, max_length=1000, pattern=r"\S")
