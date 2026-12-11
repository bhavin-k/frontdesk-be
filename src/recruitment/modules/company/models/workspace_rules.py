"""Company hiring contracts shared by the API and workflow services."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from recruitment.common.models.contracts import StrictModel

Role = Literal["admin", "manager", "recruiter", "viewer"]
Stage = Literal[
    "review", "shortlisted", "screening", "interview", "offer", "hired", "rejected", "withdrawn"
]
STAGES = (
    "review",
    "shortlisted",
    "screening",
    "interview",
    "offer",
    "hired",
    "rejected",
    "withdrawn",
)
TRANSITIONS: dict[str, set[str]] = {
    "review": {"shortlisted", "rejected", "withdrawn"},
    "shortlisted": {"review", "screening", "interview", "rejected", "withdrawn"},
    "screening": {"shortlisted", "interview", "rejected", "withdrawn"},
    "interview": {"screening", "offer", "rejected", "withdrawn"},
    "offer": {"interview", "hired", "rejected", "withdrawn"},
    "hired": set(),
    "rejected": {"review"},
    "withdrawn": {"review"},
}


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, set())


class StageChange(StrictModel):
    stage: Stage
    expected_revision: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=2000)


class ApplicationCreate(StrictModel):
    opening_id: UUID


class NoteCreate(StrictModel):
    body: str = Field(min_length=1, max_length=5000)

    @model_validator(mode="after")
    def nonblank(self) -> "NoteCreate":
        self.body = self.body.strip()
        if not self.body:
            raise ValueError("Write a note before saving.")
        return self


class PoolCreate(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def nonblank(self) -> "PoolCreate":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Enter a pool name.")
        return self


class PoolUpdate(PoolCreate):
    archived: bool = False
    expected_revision: int = Field(ge=1)


class PoolMemberCreate(StrictModel):
    candidate_id: UUID


class TagsUpdate(StrictModel):
    tags: list[str] = Field(max_length=20)
    expected_revision: int = Field(ge=0)

    @model_validator(mode="after")
    def normalized(self) -> "TagsUpdate":
        self.tags = sorted({tag.strip().casefold() for tag in self.tags if tag.strip()})
        if any(len(tag) > 50 for tag in self.tags):
            raise ValueError("Tags must be 50 characters or fewer.")
        return self


class MemberRoleUpdate(StrictModel):
    role: Role


class DictionaryItem(StrictModel):
    category: Literal["departments", "degrees", "job_types", "rejection_reasons", "tags"]
    label: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def nonblank(self) -> "DictionaryItem":
        self.label = self.label.strip()
        if not self.label:
            raise ValueError("Enter a label.")
        return self
