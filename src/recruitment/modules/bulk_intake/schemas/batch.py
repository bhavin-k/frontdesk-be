from uuid import UUID

from pydantic import EmailStr, Field, field_validator

from recruitment.modules.document_processing.schemas.documents import Contract, DocumentKind

MAX_BATCH_FILES = 30


class FileInput(Contract):
    name: str = Field(min_length=1, max_length=240)
    size: int = Field(ge=0)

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


class ConfirmIdentity(Contract):
    name: str = Field(min_length=1, max_length=200, pattern=r"\S")
    email: EmailStr
