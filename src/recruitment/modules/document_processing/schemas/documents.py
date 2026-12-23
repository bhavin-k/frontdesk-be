from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type DocumentKind = Literal["cv", "jd"]
MAX_TEXT_CHARS = 200_000
MAX_DOCUMENT_PAGES = 30


@dataclass(frozen=True, slots=True)
class DocumentPage:
    number: int
    text: str = ""
    image: str | None = None
    unverified_text: str = ""
    hidden_content: bool = False


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PageTranscript(Contract):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    readable: bool


class Evidence(Contract):
    page: int = Field(ge=1)
    quote: str = Field(min_length=1, max_length=1500)


class Employment(Contract):
    role: str
    specialization: str
    seniority: str
    responsibilities: list[str]
    start_month: str | None = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    end_month: str | None = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    current: bool
    evidence: Evidence


class Project(Contract):
    name: str
    contribution: str
    implementation: str
    outcome: str
    evidence: Evidence


class DocumentFacts(Contract):
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(max_length=8000)
    name: str | None = Field(max_length=200)
    email: str | None = Field(max_length=320)
    phone: str | None = Field(max_length=80)
    current_city: str | None = Field(default=None, max_length=160)
    current_state: str | None = Field(default=None, max_length=160)
    roles: list[str] = Field(max_length=60)
    responsibilities: list[str] = Field(max_length=80)
    skills: list[str] = Field(max_length=100)
    certifications: list[str] = Field(max_length=60)
    education: list[str] = Field(max_length=60)
    achievements: list[str] = Field(max_length=80)
    required: list[str] = Field(max_length=80)
    preferred: list[str] = Field(max_length=80)
    minimum_months: int | None = Field(ge=0, le=960)
    relevant_months: int | None = Field(ge=0, le=960)
    employment: list[Employment] = Field(max_length=60)
    projects: list[Project] = Field(max_length=70)
    missing: list[str] = Field(max_length=80)
