from typing import Literal

from pydantic import Field

from recruitment.common.models.pagination import PageQuery

type JobFamily = Literal[
    "frontend", "backend", "full_stack", "qa_testing", "cloud_devops", "data_ai", "other"
]


class JobCatalogQuery(PageQuery):
    q: str = Field(default="", max_length=120)
    category: JobFamily | None = None
    status: Literal["draft", "published", "closed", "archived"] | None = None
    sort: Literal["date", "name", "updated"] = "date"
