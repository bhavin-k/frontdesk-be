from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import ConfigDict, Field

from recruitment.common.api.schemas import Schema


class ContactPatch(Schema):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=5, max_length=1000)
    name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    mobile: str | None = Field(default=None, max_length=40)
    linkedin_url: str | None = Field(default=None, max_length=500)


class CandidateRead(Schema):
    id: UUID
    profile: dict[str, Any]
    contact_revision: int
    current_source_at: datetime | None
    contact_history: list[dict[str, Any]] = Field(default_factory=list)
    application_id: UUID | None = None
    status: str | None = None
    opening_id: UUID | None = None
    opening_title: str | None = None
    score: float | None = None
    no_matching_opening: bool = False
    latest_upload_id: UUID | None = None


class CandidateList(Schema):
    items: list[CandidateRead]
    limit: int
    offset: int


class IdentityResolve(Schema):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["link", "create", "accept", "dismiss"]
    candidate_id: UUID | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=5, max_length=1000)


class IdentityRead(Schema):
    id: UUID
    upload_id: UUID | None
    message_id: UUID | None
    candidate_id: UUID | None
    kind: str
    status: Literal["open", "resolved"]
    proposed_contacts: dict[str, Any]
    candidate_options: list[UUID]
    decision: str | None
    reason: str | None
    actor_id: UUID | None
    resolved_at: datetime | None
    candidates: list[CandidateRead] = Field(default_factory=list)


class IdentityList(Schema):
    items: list[IdentityRead]
    limit: int
    offset: int


class ResumeVersionRead(Schema):
    id: UUID
    version: int
    upload_id: UUID
    application_id: UUID
    status: str
    review_reason: str | None
    source_received_at: datetime
    current: bool


class ResumeVersionList(Schema):
    items: list[ResumeVersionRead]
    limit: int
    offset: int
