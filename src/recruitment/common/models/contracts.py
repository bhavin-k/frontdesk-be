from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(StrictModel):
    number: int | None
    text: str


class Extraction(StrictModel):
    pages: list[Page]
    method: str
    confidence: float = Field(default=1, ge=0, le=1)
