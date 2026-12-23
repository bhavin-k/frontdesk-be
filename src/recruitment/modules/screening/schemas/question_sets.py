from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

from recruitment.modules.document_processing.schemas.documents import Contract

MAX_QUESTIONS = 30
MAX_QUESTION_SOURCE_CHARS = 40_000

# Keep the generated schema compatible with Sarvam while still rejecting blank text.
type QuestionText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
]
type QuestionSetName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)
]


class Criterion(Contract):
    description: QuestionText
    points: int = Field(ge=1, le=100)


class SourceQuote(Contract):
    page: int = Field(ge=1)
    quote: str = Field(min_length=1, max_length=400)


class ScreeningQuestion(Contract):
    prompt_text: QuestionText
    category: Literal["technical", "general"]
    rubric: list[Criterion] = Field(min_length=1, max_length=8)
    required: bool = True
    allow_follow_up: bool = False
    source: SourceQuote | None = None


class ImportedQuestion(ScreeningQuestion):
    required: bool = Field()
    allow_follow_up: bool = Field()


class ImportedQuestions(Contract):
    name: QuestionSetName
    questions: list[ImportedQuestion] = Field(max_length=MAX_QUESTIONS)


class QuestionSetInput(Contract):
    name: QuestionSetName
    opening_id: UUID | None = None
    replaces: UUID | None = None
    duration_minutes: int = Field(default=10, ge=5, le=30)
    questions: list[ScreeningQuestion] = Field(min_length=1, max_length=MAX_QUESTIONS)


class QuestionSetAssignment(Contract):
    opening_id: UUID
