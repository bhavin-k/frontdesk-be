from typing import Annotated
from uuid import UUID

from fastapi import Query
from fastapi.responses import FileResponse

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.modules.screening.models.catalog import screening_catalog
from recruitment.modules.screening.schemas.catalog import ScreeningCatalogQuery
from recruitment.modules.screening.services import consent, screening_result
from recruitment.modules.screening.services.recording_waveform import recording_waveform


def catalog(filters: Annotated[ScreeningCatalogQuery, Query()], hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        return screening_catalog(connection, hr.tenant_id, filters)


def review(screening: UUID, hr: HR, feature: Feature) -> Row:
    return screening_result.screening_result(feature.database, hr.tenant_id, screening)


def withdraw_consent(screening: UUID, hr: HR, feature: Feature) -> Row:
    return consent.withdraw_by_hr(feature.database, hr, screening)


def transcript(screening: UUID, attempt: UUID, hr: HR, feature: Feature) -> Row:
    return screening_result.transcript(
        feature.database, hr.tenant_id, screening, attempt, role=hr.role
    )


def retry_alignment(screening: UUID, attempt: UUID, hr: HR, feature: Feature) -> Row:
    return screening_result.retry_alignment(feature.database, hr.tenant_id, screening, attempt)


def audio(screening: UUID, attempt: UUID, hr: HR, feature: Feature) -> FileResponse:
    with feature.database.transaction() as connection:
        row = screening_result.attempt(connection, hr.tenant_id, screening, attempt)
    path = screening_result.recording_path(feature.recordings_dir, attempt, row["object_key"])
    return FileResponse(
        path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"}
    )


def waveform(screening: UUID, attempt: UUID, hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        row = screening_result.attempt(connection, hr.tenant_id, screening, attempt)
    return recording_waveform(
        screening_result.recording_path(feature.recordings_dir, attempt, row["object_key"])
    )
