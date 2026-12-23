from typing import Literal
from uuid import UUID

from pydantic import Field

from recruitment.common.models.pagination import PageQuery
from recruitment.modules.document_processing.schemas.documents import Contract

type JobFamily = Literal[
    "frontend", "backend", "full_stack", "qa_testing", "cloud_devops", "data_ai", "other"
]


class JobCatalogQuery(PageQuery):
    q: str = Field(default="", max_length=120)
    category: JobFamily | None = None
    status: Literal["draft", "published", "closed", "archived"] | None = None
    sort: Literal["date", "name", "updated"] = "date"


class OpeningFormInput(Contract):
    id: UUID
    title: str = Field(min_length=1, max_length=200, pattern=r"\S")
    description: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    requirements: str = Field(default="", max_length=4000)
    minimum_months: int | None = Field(default=None, ge=0, le=960)
    has_attachment: bool = False


class OpeningStatusChange(Contract):
    revision_id: UUID
    status: Literal["open", "closed"]


class JobNotes(Contract):
    required: list[str] = Field(max_length=20)
    preferred: list[str] = Field(max_length=20)
    minimum_months: int | None = Field(ge=0, le=960)
    experience_quote: str | None = Field(max_length=300)
