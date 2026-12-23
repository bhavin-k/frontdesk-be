from typing import Literal

from pydantic import Field

from recruitment.modules.document_processing.schemas.documents import Contract

type OpeningField = Literal[
    "current_city", "notice_period", "expected_salary", "relocation", "work_mode"
]
type InformationField = Literal[
    "full_name",
    "phone",
    "current_city",
    "current_state",
    "notice_period",
    "expected_salary",
    "relocation",
    "work_mode",
]


class InformationSettings(Contract):
    fields: set[OpeningField]


class InformationAnswer(Contract):
    field: InformationField
    value: str = Field(min_length=1, max_length=160)
    quote: str = Field(min_length=1, max_length=350)


class InformationAnswers(Contract):
    answers: list[InformationAnswer] = Field(max_length=8)
