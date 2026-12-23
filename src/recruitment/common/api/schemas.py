from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr

from recruitment.modules.company.models.workspace_rules import Role


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Credentials(Schema):
    email: EmailStr
    password: SecretStr = Field(min_length=1, max_length=128)


class Registration(Credentials):
    name: str = Field(min_length=1, max_length=200, pattern=r"\S")
    password: SecretStr = Field(min_length=8, max_length=128)


class SessionRead(Schema):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class TenantCreate(Schema):
    name: str = Field(min_length=1, max_length=200)


class TenantRead(Schema):
    id: UUID
    name: str
    timezone: Literal["Asia/Kolkata"]
    role: Role


class MemberCreate(Schema):
    user_id: UUID


class MemberRead(Schema):
    user_id: UUID
    role: Role
    name: str | None = None
    email: str | None = None


class MembershipRead(Schema):
    tenant_id: UUID
    name: str
    role: Role


class MeRead(Schema):
    user_id: UUID
    memberships: list[MembershipRead]


class RetentionRead(Schema):
    rejected_retention_days: int
    other_candidate_retention_days: int


class RetentionPatch(Schema):
    rejected_retention_days: int | None = Field(default=None, ge=1, le=3650)
    other_candidate_retention_days: int | None = Field(default=None, ge=1, le=3650)


class ErrorDetails(Schema):
    code: str
    message: str
    request_id: str
    details: list[dict[str, Any]] = Field(default_factory=list)


class ErrorResponse(Schema):
    error: ErrorDetails
