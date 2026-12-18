from uuid import UUID

from fastapi.responses import FileResponse

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.modules.screening.services import screening_result


def review(screening: UUID, hr: HR, feature: Feature) -> Row:
    return screening_result.screening_result(feature.database, hr.tenant_id, screening)


def transcript(screening: UUID, attempt: UUID, hr: HR, feature: Feature) -> Row:
    return screening_result.transcript(feature.database, hr.tenant_id, screening, attempt)


def retry_alignment(screening: UUID, attempt: UUID, hr: HR, feature: Feature) -> Row:
    return screening_result.retry_alignment(feature.database, hr.tenant_id, screening, attempt)


def audio(screening: UUID, attempt: UUID, hr: HR, feature: Feature) -> FileResponse:
    with feature.database.transaction() as connection:
        row = screening_result.attempt(connection, hr.tenant_id, screening, attempt)
    path = screening_result.recording_path(feature.recordings_dir, attempt, row["object_key"])
    return FileResponse(
        path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"}
    )
