from typing import Literal
from uuid import UUID

from pydantic import EmailStr, Field, field_validator, model_validator

from recruitment.modules.document_processing.schemas.documents import Contract, DocumentKind

MAX_BATCH_FILES = 30


class FileInput(Contract):
    name: str = Field(min_length=1, max_length=240)
    size: int = Field(ge=0)
    additional_details: str | None = Field(default=None, max_length=4000)

    @field_validator("name")
    @classmethod
    def safe_name(cls, value: str) -> str:
        if any(not char.isprintable() or char in "/\\:" for char in value):
            raise ValueError("Use a file name without a path.")
        return value


class CreateBatch(Contract):
    id: UUID
    kind: DocumentKind
    files: list[FileInput] = Field(min_length=1, max_length=MAX_BATCH_FILES)
    opening_id: UUID | None = None

    @model_validator(mode="after")
    def validate_target(self) -> "CreateBatch":
        if self.opening_id and (self.kind != "jd" or len(self.files) != 1):
            raise ValueError("Select one JD when replacing an existing description.")
        return self


class ConfirmIdentity(Contract):
    name: str = Field(min_length=1, max_length=200, pattern=r"\S")
    email: EmailStr | None = None
    # Emailed CVs that match an existing candidate from another address need an HR decision.
    decision: Literal["keep_existing", "switch_to_sender", "new_candidate"] | None = None

    @model_validator(mode="after")
    def validate_choice(self) -> "ConfirmIdentity":
        if (self.email is None) == (self.decision is None):
            raise ValueError("Enter an email or choose how to handle the sender's address.")
        return self


class CandidateDetails(Contract):
    name: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    current_city: str | None = Field(default=None, max_length=160, pattern=r"\S")
    current_state: str | None = Field(default=None, max_length=160, pattern=r"\S")
    total_months: int | None = Field(default=None, ge=0, le=960)
    relevant_months: int | None = Field(default=None, ge=0, le=960)
    job_revision_id: UUID | None = None
    note: str = Field(default="", max_length=4000)

    @model_validator(mode="after")
    def validate_details(self) -> "CandidateDetails":
        if self.relevant_months is not None and self.job_revision_id is None:
            raise ValueError("Choose the matching job to confirm relevant experience.")
        if (
            self.total_months is not None
            and self.relevant_months is not None
            and self.relevant_months > self.total_months
        ):
            raise ValueError("Relevant experience cannot exceed total experience.")
        return self
