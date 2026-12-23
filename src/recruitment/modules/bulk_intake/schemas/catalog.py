from typing import Literal

from pydantic import Field

from recruitment.common.models.pagination import PageQuery


class CVCatalogQuery(PageQuery):
    q: str = Field(default="", max_length=120)
    status: str | None = Field(default=None, max_length=40)
    sort: Literal["date", "name"] = "date"
    needs_details: bool = False
    source: Literal["upload", "email"] | None = None
    city: str = Field(default="", max_length=160)
    state: str = Field(default="", max_length=160)
