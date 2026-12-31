from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from recruitment.common.models.pagination import PageQuery
from recruitment.modules.document_processing.schemas.documents import Contract

type PipelineStep = Literal[
    "review", "shortlisted", "waiting", "scheduled", "screening_review", "interview", "closed"
]


class PipelineQuery(PageQuery):
    opening: UUID | None = None
    candidate: UUID | None = None
    step: PipelineStep | None = None
    q: str = Field(default="", max_length=150)
    interview_ready: bool = False


class ContactDecision(Contract):
    action: Literal["allow", "reject", "correct"]
    phone: str = Field(min_length=10, max_length=24)


class AlertDecision(Contract):
    decision: Literal["confirm", "dismiss"]


class ApplicationAction(Contract):
    request_id: UUID
    action: Literal[
        "interview",
        "reschedule_interview",
        "reject",
        "log_call",
        "reopen",
        "reopen_interview",
        "retake",
        "pause",
        "resume",
        "reschedule",
        "resend_invite",
    ]
    screening_id: UUID | None = None
    reason: str = Field(default="", max_length=500)
    note: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    interview_at: datetime | None = None

    @model_validator(mode="after")
    def interview_time(self) -> "ApplicationAction":
        if self.action in {"interview", "reopen_interview", "reschedule_interview"}:
            if (
                not self.interview_at
                or not self.interview_at.tzinfo
                or self.interview_at <= datetime.now(UTC)
            ):
                raise ValueError("Choose a future interview date and time with a timezone.")
        elif self.interview_at is not None:
            raise ValueError("An interview time is only valid for an interview.")
        return self


class RecruiterMail(Contract):
    request_id: UUID
    subject: str = Field(min_length=1, max_length=200, pattern=r"^[^\r\n]+$")
    body: str = Field(min_length=1, max_length=10000, pattern=r"\S")
    reply_to: UUID | None = None
    decision: ApplicationAction | None = None
