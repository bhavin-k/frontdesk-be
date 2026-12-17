from typing import Literal
from uuid import UUID

from pydantic import Field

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
    action: Literal["interview", "reject", "log_call", "pause", "resume", "reschedule"]
    note: str = Field(min_length=1, max_length=1000, pattern=r"\S")
