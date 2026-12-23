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


class ApplicationAction(Contract):
    request_id: UUID
    action: Literal[
        "interview", "reschedule_interview", "reject", "log_call", "pause", "resume", "reschedule"
    ]
    note: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    interview_at: datetime | None = None

    @model_validator(mode="after")
    def interview_time(self) -> "ApplicationAction":
        if self.action in {"interview", "reschedule_interview"}:
            if (
                not self.interview_at
                or not self.interview_at.tzinfo
                or self.interview_at <= datetime.now(UTC)
            ):
                raise ValueError("Choose a future interview date and time with a timezone.")
        elif self.interview_at is not None:
            raise ValueError("An interview time is only valid for an interview.")
        return self
