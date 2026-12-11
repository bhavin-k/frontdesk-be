"""Versioned public application forms and deterministic answer grading."""

from typing import Any, Literal

from pydantic import EmailStr, Field, model_validator

from recruitment.common.models.contracts import StrictModel


class FormQuestion(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    label: str = Field(min_length=1, max_length=300)
    kind: Literal["text", "number", "choice", "boolean"] = "text"
    required: bool = True
    options: list[str] = Field(default_factory=list, max_length=10)
    preferred_answer: str | float | bool | None = None
    points: int = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def valid(self) -> "FormQuestion":
        self.label = self.label.strip()
        if not self.label:
            raise ValueError("Question labels cannot be blank.")
        if self.kind == "choice" and (
            len(self.options) < 2
            or len(set(self.options)) != len(self.options)
            or any(not o.strip() or len(o) > 200 for o in self.options)
        ):
            raise ValueError("Choice questions require 2–10 distinct options.")
        if self.kind != "choice" and self.options:
            raise ValueError("Only choice questions can have options.")
        if self.points and self.preferred_answer is None:
            raise ValueError("A scored question needs a preferred answer.")
        if self.preferred_answer is not None:
            validate_answer(self, self.preferred_answer)
        return self


def validate_answer(question: FormQuestion, value: Any) -> None:
    if question.kind in {"text", "choice"}:
        if not isinstance(value, str) or not value.strip() or len(value) > 4000:
            raise ValueError(f"Enter a valid answer for {question.label}.")
        if question.kind == "choice" and value not in question.options:
            raise ValueError(f"Choose one listed option for {question.label}.")
    elif question.kind == "boolean" and not isinstance(value, bool):
        raise ValueError(f"Choose yes or no for {question.label}.")
    elif question.kind == "number" and (
        type(value) not in {float, int} or not -1e9 <= value <= 1e9
    ):
        raise ValueError(f"Enter a finite number for {question.label}.")


class PublicationUpdate(StrictModel):
    enabled: bool
    expected_revision: int = Field(ge=0)
    consent_text: str = Field(min_length=20, max_length=2000)
    questions: list[FormQuestion] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def distinct(self) -> "PublicationUpdate":
        if len({q.id for q in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique.")
        return self


class PublicApplication(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    email: EmailStr
    form_revision: int = Field(ge=1)
    consent: Literal[True]
    answers: dict[str, str | float | bool | None] = Field(default_factory=dict)
    source: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def bounded(self) -> "PublicApplication":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Enter your name.")
        if len(self.answers) > 5:
            raise ValueError("Too many answers.")
        if set(self.source) - {
            "utm_source",
            "utm_medium",
            "utm_campaign",
            "utm_content",
            "utm_term",
        } or any(len(v) > 200 for v in self.source.values()):
            raise ValueError("Invalid application source.")
        return self


def grade_answers(questions: list[FormQuestion], answers: dict[str, Any]) -> dict[str, Any]:
    if set(answers) - {q.id for q in questions}:
        raise ValueError("The application contains an unknown question.")
    result, total, maximum = [], 0, 0
    for q in questions:
        value = answers.get(q.id)
        absent = value is None or value == ""
        if absent and q.required:
            raise ValueError(f"Answer {q.label}.")
        if not absent:
            validate_answer(q, value)
        matched = (
            not absent
            and q.preferred_answer is not None
            and type(value) is type(q.preferred_answer)
            and value == q.preferred_answer
        )
        if (
            q.kind == "number"
            and value is not None
            and not absent
            and q.preferred_answer is not None
        ):
            matched = float(value) == float(q.preferred_answer)
        points = q.points if matched else 0
        total += points
        maximum += q.points
        result.append({"question_id": q.id, "points": points, "maximum": q.points})
    return {"points": total, "maximum": maximum, "items": result}
