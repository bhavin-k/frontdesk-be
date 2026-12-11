"""Shared atomic CV storage for HTTP uploads and mailbox attachment jobs."""

import hashlib
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from recruitment.common.models.opening import Opening
from recruitment.common.models.providers import FileStorage
from recruitment.common.services.persistence import advisory_lock, emit, missing
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow
from recruitment.modules.document_processing.adapters.file_storage import PostgresFileStorage
from recruitment.modules.document_processing.models.resume_extraction import ResumeExtraction
from recruitment.modules.document_processing.models.resume_file import ResumeFile
from recruitment.modules.email.models.phase2 import MailAttachment, MailAttachmentUpload
from recruitment.modules.intake.models.cv_upload import CVUpload
from recruitment.modules.openings.services.openings import openings_at
from recruitment.modules.retention.models.retention import deadline
from recruitment.modules.retention.models.retention_setting import RetentionSetting


def store_cv(
    session: Session,
    tenant_id: UUID,
    opening_id: UUID | None,
    content: bytes,
    mime_type: str,
    source_received_at: datetime | None = None,
    storage_factory: Callable[[Session, UUID], FileStorage] = PostgresFileStorage,
) -> tuple[CVUpload, bool]:
    advisory_lock(session, f"tenant:{tenant_id}")
    received_at = source_received_at or utcnow()
    matching_openings = openings_at(session, received_at)
    if opening_id is not None:
        opening = session.scalar(select(Opening).where(Opening.id == opening_id).with_for_update())
        if not opening:
            raise missing()
        if not any(item["opening_id"] == str(opening_id) for item in matching_openings):
            raise AppError("OPENING_NOT_ACTIVE", "This opening is not accepting CVs.", 409)
    digest = hashlib.sha256(content).hexdigest()
    advisory_lock(session, f"file:{tenant_id}:{digest}")
    existing = session.scalar(
        select(CVUpload)
        .join(ResumeFile, CVUpload.file_id == ResumeFile.id)
        .where(ResumeFile.sha256 == digest, CVUpload.opening_id == opening_id)
    )
    if existing:
        return existing, False
    settings = session.scalar(select(RetentionSetting))
    assert settings is not None
    file_id = UUID(storage_factory(session, tenant_id).store(content, mime_type))
    record = CVUpload(
        id=uuid4(),
        tenant_id=tenant_id,
        opening_id=opening_id,
        file_id=file_id,
        source_received_at=received_at,
        matching_openings=matching_openings,
        retention_expires_at=deadline(
            utcnow(), None, other_days=settings.other_candidate_retention_days
        ),
    )
    session.add(record)
    session.flush()
    emit(session, tenant_id, "cv.uploaded", record.id, f"cv.uploaded:{record.id}")
    return record, True


def link_mail_upload(session: Session, tenant: UUID, attachment: UUID, upload: UUID) -> None:
    if not session.scalar(
        select(MailAttachmentUpload.id).where(
            MailAttachmentUpload.attachment_id == attachment,
            MailAttachmentUpload.upload_id == upload,
        )
    ):
        session.add(
            MailAttachmentUpload(tenant_id=tenant, attachment_id=attachment, upload_id=upload)
        )
        session.flush()


def distribute_company_cv(
    session: Session,
    upload: CVUpload,
    candidate: UUID,
    *,
    received_at: datetime | None = None,
    snapshots: list[dict[str, Any]] | None = None,
    attachment_ids: list[UUID] | None = None,
) -> list[UUID]:
    """Reuse the scanned, parsed profile; each job gets an independent application job."""
    advisory_lock(session, f"tenant:{upload.tenant_id}")
    extraction = session.scalar(
        select(ResumeExtraction).where(ResumeExtraction.upload_id == upload.id)
    )
    file = session.get(ResumeFile, upload.file_id)
    if not extraction or not file:
        raise AppError("CV_NOT_READY", "Finish processing this CV before distributing it.", 409)
    attachments = (
        attachment_ids
        if attachment_ids is not None
        else list(
            session.scalars(select(MailAttachment.id).where(MailAttachment.upload_id == upload.id))
        )
    )
    targets = snapshots if snapshots is not None else upload.matching_openings
    result = []
    for target in targets:
        child, created = store_cv(
            session,
            upload.tenant_id,
            UUID(target["opening_id"]),
            file.content,
            file.mime_type,
            source_received_at=received_at or upload.source_received_at,
        )
        if created:
            child.resolved_candidate_id = candidate
            child.identity_choice = upload.identity_choice
            child.matching_openings = [deepcopy(target)]
            session.add(
                ResumeExtraction(
                    tenant_id=upload.tenant_id,
                    upload_id=child.id,
                    pages=deepcopy(extraction.pages),
                    method=extraction.method,
                    confidence=extraction.confidence,
                    profile=deepcopy(extraction.profile),
                    profile_model=extraction.profile_model,
                    prompt_version=extraction.prompt_version,
                )
            )
        for attachment in attachments:
            link_mail_upload(session, upload.tenant_id, attachment, child.id)
        result.append(child.id)
    return result
