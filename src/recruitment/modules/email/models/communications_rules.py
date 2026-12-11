import re
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from recruitment.common.models.contracts import StrictModel

VARIABLES = {"candidate_name", "job_title", "company_name"}


def validate_template(value: str) -> str:
    for variable in re.findall(r"\{\{(.*?)\}\}", value, re.DOTALL):
        if variable.strip() not in VARIABLES:
            raise ValueError("Use only candidate_name, job_title and company_name variables.")
    if "{{" in re.sub(r"\{\{.*?\}\}", "", value, flags=re.DOTALL):
        raise ValueError("Close every template variable.")
    return value.strip()


class EmailContent(StrictModel):
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)

    @field_validator("subject", "body")
    @classmethod
    def content(cls, value: str) -> str:
        value = validate_template(value)
        if not value:
            raise ValueError("Content cannot be blank.")
        return value

    @field_validator("subject")
    @classmethod
    def header(cls, value: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("The subject must be a single line.")
        return value


class TemplateCreate(EmailContent):
    name: str = Field(min_length=1, max_length=100, pattern=r"\S")


class TemplateUpdate(TemplateCreate):
    expected_revision: int = Field(ge=1)
    archived: bool = False


class EmailPreview(EmailContent):
    application_id: UUID


class EmailQueue(EmailPreview):
    expected_preview: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: Literal[True]


class EmailPreference(StrictModel):
    blocked: bool
    reason: str = Field(min_length=3, max_length=500, pattern=r"\S")
    expected_revision: int = Field(ge=0)
