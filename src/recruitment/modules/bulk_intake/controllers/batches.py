from typing import Annotated
from uuid import UUID

from fastapi import Query, UploadFile

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.common.models.pagination import PageQuery
from recruitment.common.services.observability import annotate
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.catalog import cv_revision, list_cvs
from recruitment.modules.bulk_intake.models.summary import intake_metrics
from recruitment.modules.bulk_intake.schemas.batch import (
    CandidateDetails,
    ConfirmIdentity,
    CreateBatch,
)
from recruitment.modules.bulk_intake.schemas.catalog import CVCatalogQuery
from recruitment.modules.bulk_intake.services.details import save_details
from recruitment.modules.bulk_intake.services.job_tracing import trace_recruiter_action
from recruitment.modules.cv_matching.models.match_runs import match_runs
from recruitment.modules.cv_matching.schemas.assessment import REVIEW_THRESHOLD
from recruitment.modules.cv_matching.schemas.rematch import RematchRequest
from recruitment.modules.cv_matching.services.rematch import request_rematch
from recruitment.modules.document_processing.adapters.documents import MAX_BYTES


def create_batch(payload: CreateBatch, hr: HR, feature: Feature) -> Row:
    return feature.batches.create(hr, payload)


def batch(batch: UUID, hr: HR, feature: Feature) -> Row:
    return feature.batches.batch(hr.tenant_id, batch)


def recent(filters: Annotated[PageQuery, Query()], hr: HR, feature: Feature) -> Row:
    return feature.batches.recent_page(hr.tenant_id, filters)


def incoming_emails(hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        items = connection.execute(
            """SELECT m.id,m.from_address,m.subject,m.received_at,t.intake_status,
                      m.template_data->>'intent' AS intent,
                      CASE WHEN EXISTS (SELECT 1 FROM frontdesk.audit_events a
                          WHERE a.tenant_id=m.tenant_id
                            AND a.id::text=m.template_data->>'batch')
                           THEN m.template_data->>'batch' END AS batch_id
               FROM frontdesk.email_messages m
               JOIN frontdesk.email_threads t ON (t.tenant_id,t.id)=(m.tenant_id,m.thread_id)
               WHERE m.tenant_id=%s AND m.kind='application_intake'
               ORDER BY m.received_at DESC,m.id DESC LIMIT 20""",
            (hr.tenant_id,),
        ).fetchall()
    return {"items": items}


def cv_catalog(filters: Annotated[CVCatalogQuery, Query()], hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        return list_cvs(connection, hr.tenant_id, filters)


def cv_details(revision: UUID, hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        return cv_revision(connection, hr.tenant_id, revision)


def update_details(revision: UUID, payload: CandidateDetails, hr: HR, feature: Feature) -> Row:
    return save_details(feature.database, hr, revision, payload)


def rematch(revision: UUID, payload: RematchRequest, hr: HR, feature: Feature) -> Row:
    with (
        trace_recruiter_action(feature.telemetry, "phase2.request_rematch", hr.tenant_id, revision),
        feature.database.transaction() as connection,
    ):
        return request_rematch(connection, hr, revision, payload.request_id)


def summary(hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        metrics = intake_metrics(connection, hr.tenant_id)
        runs = match_runs(connection, hr.tenant_id) + match_runs(connection, hr.tenant_id, cv=True)
    ready = feature.review.matches_page(hr.tenant_id, 1, 0)
    return {
        **metrics,
        "ready_for_hr": ready["total"],
        "runs": runs,
        "review_threshold": REVIEW_THRESHOLD,
    }


def upload(batch: UUID, file_id: UUID, file: UploadFile, hr: HR, feature: Feature) -> Row:
    with trace_recruiter_action(
        feature.telemetry, "phase2.upload_document", hr.tenant_id, file_id
    ) as observation:
        content = file.file.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise AppError("FILE_SIZE", "Upload a file no larger than 10 MB.", 413)
        result = feature.batches.upload(hr, batch, file_id, content)
        annotate(observation, output={"stored": True, "bytes": len(content)})
        return result


def file_details(file: UUID, hr: HR, feature: Feature) -> Row:
    return feature.batches.details(hr.tenant_id, file)


def page(file: UUID, page: int, hr: HR, feature: Feature) -> Row:
    return feature.previews.page(hr.tenant_id, file, page)


def retry(file: UUID, hr: HR, feature: Feature) -> Row:
    return feature.batches.retry(hr.tenant_id, file)


def confirm(file: UUID, payload: ConfirmIdentity, hr: HR, feature: Feature) -> Row:
    with trace_recruiter_action(
        feature.telemetry, "phase2.confirm_identity", hr.tenant_id, file
    ) as observation:
        revision = feature.candidates.confirm(hr.tenant_id, file, payload)
        annotate(observation, output={"confirmed": True})
        return {"revision_id": revision}
