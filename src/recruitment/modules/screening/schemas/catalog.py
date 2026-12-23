from typing import Literal
from uuid import UUID

from pydantic import Field

from recruitment.common.models.pagination import PageQuery


class ScreeningCatalogQuery(PageQuery):
    opening: UUID | None = None
    q: str = Field(default="", max_length=120)
    status: Literal["completed", "attention", "in_progress"] | None = None
    sort: Literal["date", "score", "name"] = "date"
