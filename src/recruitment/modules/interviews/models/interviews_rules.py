from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from recruitment.common.models.contracts import StrictModel


class InterviewCreate(StrictModel):
    application_id: UUID
    interviewer_id: UUID
    starts_at: AwareDatetime
    duration_minutes: int = Field(default=30, ge=15, le=120)
    mode: Literal["onsite", "phone", "video"] = "video"
    location: str = Field(min_length=3, max_length=1000)
    questions: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def bounded_questions(self) -> "InterviewCreate":
        if any(not value.strip() or len(value) > 2000 for value in self.questions):
            raise ValueError("Questions must contain 1–2000 characters.")
        self.questions = [value.strip() for value in self.questions]
        return self

    def ends_at(self) -> datetime:
        return self.starts_at + timedelta(minutes=self.duration_minutes)


class InterviewAction(StrictModel):
    action: Literal["reschedule", "cancel", "complete", "no_show"]
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=3, max_length=2000)
    starts_at: AwareDatetime | None = None
    duration_minutes: int = Field(default=30, ge=15, le=120)

    @model_validator(mode="after")
    def needs_time(self) -> "InterviewAction":
        if self.action == "reschedule" and self.starts_at is None:
            raise ValueError("Choose the new interview time.")
        if not self.reason.strip():
            raise ValueError("Enter a reason.")
        return self


class Criterion(StrictModel):
    criterion: Literal["technical", "problem_solving", "communication"]
    rating: int = Field(ge=0, le=5)
    evidence: str = Field(min_length=10, max_length=3000)


class ScorecardCreate(StrictModel):
    criteria: list[Criterion] = Field(min_length=3, max_length=3)
    recommendation: Literal["advance", "hold", "do_not_advance"]
    summary: str = Field(min_length=10, max_length=5000)

    @model_validator(mode="after")
    def distinct(self) -> "ScorecardCreate":
        if len({item.criterion for item in self.criteria}) != 3:
            raise ValueError("Assess each criterion once.")
        if any(len(item.evidence.strip()) < 10 for item in self.criteria):
            raise ValueError("Describe evidence for each rating.")
        return self


class InterviewPreferences(StrictModel):
    expected_revision: int = Field(ge=0)
    interviewer_name: str = Field(min_length=2, max_length=100)
    language: Literal["en-IN", "hi-IN", "gu-IN"] = "en-IN"
    duration_minutes: int = Field(default=30, ge=15, le=60)
    start_hour: int = Field(default=9, ge=8, le=19)
    end_hour: int = Field(default=18, ge=9, le=20)
    weekdays: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4], min_length=1, max_length=7)
    introduction: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def valid_window(self) -> "InterviewPreferences":
        if self.start_hour >= self.end_hour:
            raise ValueError("The end hour must follow the start hour.")
        if len(set(self.weekdays)) != len(self.weekdays) or any(
            d not in range(7) for d in self.weekdays
        ):
            raise ValueError("Select distinct days from Monday to Sunday.")
        return self
