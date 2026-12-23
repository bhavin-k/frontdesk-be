from typing import Annotated
from uuid import UUID

from fastapi import Form, Query, UploadFile

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.document_processing.adapters.documents import MAX_BYTES
from recruitment.modules.screening.schemas.information import InformationSettings
from recruitment.modules.screening.schemas.question_sets import (
    ImportedQuestions,
    QuestionSetAssignment,
    QuestionSetInput,
)
from recruitment.modules.screening.services import question_sets


def read(
    hr: HR,
    feature: Feature,
    opening: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str, Query(max_length=120)] = "",
) -> Row:
    return question_sets.read_question_sets(
        feature.database, hr.tenant_id, opening, limit, offset, q
    )


def detail(question_set: UUID, hr: HR, feature: Feature) -> Row:
    return question_sets.question_set_details(feature.database, hr.tenant_id, question_set)


def publish(payload: QuestionSetInput, hr: HR, feature: Feature) -> Row:
    return question_sets.publish_questions(feature.database, hr, payload)


def assign(question_set: UUID, payload: QuestionSetAssignment, hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        question_sets.assign(connection, hr.tenant_id, payload.opening_id, question_set)
    return {"id": question_set}


def configure_information(
    opening: UUID, payload: InformationSettings, hr: HR, feature: Feature
) -> Row:
    return question_sets.configure_information(feature.database, hr.tenant_id, opening, payload)


def extract(
    hr: HR,
    feature: Feature,
    text: Annotated[str | None, Form()] = None,
    file: UploadFile | None = None,
) -> ImportedQuestions:
    pdf = None
    if file is not None:
        content = file.file.read(MAX_BYTES + 1)
        if not content or len(content) > MAX_BYTES:
            raise AppError("FILE_SIZE", "Upload a nonempty file up to 10 MB.", 413)
        name = (file.filename or "").casefold()
        if name.endswith((".txt", ".md")):
            try:
                text = content.decode("utf-8-sig")
            except UnicodeDecodeError as error:
                raise AppError("QUESTION_SOURCE_FORMAT", "Use a UTF-8 text file.", 422) from error
        elif name.endswith(".pdf"):
            pdf = content
        else:
            raise AppError("QUESTION_SOURCE_FORMAT", "Upload a Markdown, TXT, or PDF file.", 415)
    try:
        return question_sets.import_questions(feature.worker.documents, text, pdf)
    except ProviderError as error:
        raise AppError(
            error.code, "Question import is temporarily unavailable. Try again.", 503
        ) from error
