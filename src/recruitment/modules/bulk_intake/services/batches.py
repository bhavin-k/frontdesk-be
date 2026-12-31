import hashlib
from pathlib import PurePath
from uuid import UUID

from psycopg import sql
from psycopg.types.json import Jsonb

from recruitment.common.models.database import Row
from recruitment.common.models.pagination import PageQuery, page_order, page_result
from recruitment.common.services.database import LocalAssets, SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import (
    BATCH_EVENT,
    enqueue,
    manifest_id,
    missing,
    read_asset,
    read_batch,
    requeue,
    update_asset,
)
from recruitment.modules.bulk_intake.schemas.batch import CreateBatch
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.candidates.models.profiles import normalize_phone
from recruitment.modules.cv_matching.models.revisions import GRADES_PREFIX, retry_failed_grades
from recruitment.modules.cv_matching.schemas.assessment import documented_experience
from recruitment.modules.document_processing.adapters.documents import DOCX, MAX_BYTES, PDF

MIME_BY_EXT = {".pdf": PDF, ".docx": DOCX}
EMAIL_BODY_MIME = "text/plain"


class BulkIntake:
    def __init__(self, database: SharedDatabase, storage: LocalAssets) -> None:
        self.database = database
        self.storage = storage

    def create(
        self, identity: ActorIdentity, request: CreateBatch, *, email_source: Row | None = None
    ) -> Row:
        manifest = request.model_dump(mode="json", exclude_none=True)
        if email_source:
            manifest["email_source"] = email_source
        tenant = identity.tenant_id
        with self.database.transaction() as connection:
            actor = ensure_member(connection, identity)
            lock(connection, f"phase2-batch:{tenant}:{request.id}")
            if (
                request.opening_id
                and not connection.execute(
                    """SELECT id FROM frontdesk.job_openings WHERE tenant_id=%s AND id=%s
                   AND status IN ('draft','open')""",
                    (tenant, request.opening_id),
                ).fetchone()
            ):
                raise missing()
            append(
                connection,
                AuditEvent(
                    request.id, tenant, actor, BATCH_EVENT, "document_batch", request.id, manifest
                ),
            )
            saved = read_batch(connection, tenant, request.id)["after_data"]
            if saved != manifest:
                raise AppError("IDEMPOTENCY_CONFLICT", "A different batch uses this ID.", 409)
        return self.batch(tenant, request.id)

    def batch(self, tenant: UUID, batch: UUID) -> Row:
        with self.database.transaction() as connection:
            manifest = read_batch(connection, tenant, batch)["after_data"]
            errors: Row = {}
            if source := manifest.get("email_source"):
                email = connection.execute(
                    """SELECT template_data->'attachment_errors' AS errors
                       FROM frontdesk.email_messages WHERE tenant_id=%s AND id=%s""",
                    (tenant, source["message_id"]),
                ).fetchone()
                errors = (email or {}).get("errors") or {}
            assets = connection.execute(
                """SELECT id, metadata FROM frontdesk.assets
                   WHERE tenant_id = %s AND metadata->>'phase2_batch' = %s
                   """,
                (tenant, str(batch)),
            ).fetchall()
        states = {str(row["id"]): row["metadata"] for row in assets}
        email_body = bool((manifest.get("email_source") or {}).get("body_only"))
        files = []
        for index, descriptor in enumerate(manifest["files"]):
            file = str(manifest_id(batch, index))
            state = states.get(file, {})
            issue = descriptor_issue(descriptor, email_body=email_body) or errors.get(file)
            files.append(
                {
                    "id": file,
                    "name": "Deleted file"
                    if state.get("status") == "deleted"
                    else descriptor["name"],
                    "status": state.get("status", "rejected" if issue else "awaiting_upload"),
                    "code": state.get("code", issue),
                    "retryable": state.get("retryable", False),
                    "revision_id": state.get("revision_id"),
                    "duplicate_revision_id": state.get("duplicate_revision_id"),
                    "opening_id": state.get("opening_id"),
                    "contact_needed": state.get("contact_needed", False),
                    "has_asset": bool(state),
                }
            )
        return {
            "id": batch,
            "kind": manifest["kind"],
            "files": files,
            "source": "email" if manifest.get("email_source") else "upload",
        }

    def recent(self, tenant: UUID) -> list[Row]:
        with self.database.transaction() as connection:
            return connection.execute(
                """SELECT id,occurred_at,after_data->>'kind' AS kind,
                          CASE WHEN after_data ? 'email_source' THEN 'email'
                               ELSE 'upload' END AS source,
                          jsonb_array_length(after_data->'files') AS file_count
                   FROM frontdesk.audit_events WHERE tenant_id=%s AND event_type=%s
                   ORDER BY occurred_at DESC,id DESC LIMIT 30""",
                (tenant, BATCH_EVENT),
            ).fetchall()

    def recent_page(self, tenant: UUID, filters: PageQuery) -> Row:
        with self.database.transaction() as connection:
            return page_result(
                connection,
                sql.SQL("""SELECT id,occurred_at,after_data->>'kind' AS kind,
                                  CASE WHEN after_data ? 'email_source' THEN 'email'
                                       ELSE 'upload' END AS source,
                                  jsonb_array_length(after_data->'files') AS file_count
                           FROM frontdesk.audit_events WHERE tenant_id=%s AND event_type=%s"""),
                (tenant, BATCH_EVENT),
                page_order("occurred_at", filters.direction),
                filters.limit,
                filters.offset,
            )

    def upload(self, identity: ActorIdentity, batch: UUID, file: UUID, content: bytes) -> Row:
        tenant = identity.tenant_id
        with self.database.transaction() as connection:
            actor = ensure_member(connection, identity)
            manifest = read_batch(connection, tenant, batch)["after_data"]
            descriptor = next(
                (
                    item
                    for index, item in enumerate(manifest["files"])
                    if manifest_id(batch, index) == file
                ),
                None,
            )
            if descriptor is None:
                raise missing()
            email_source = manifest.get("email_source") or {}
            email_body = bool(email_source.get("body_only"))
            # Mail providers report attachment sizes with metadata, so check the decoded bytes.
            checked = {**descriptor, "size": len(content)} if email_source else descriptor
            if descriptor_issue(checked, email_body=email_body) or len(content) != checked["size"]:
                raise AppError("FILE_SIZE_OR_TYPE", "Upload the PDF or DOCX selected for this row.")
            fingerprint = hashlib.sha256(content).digest()
            lock(connection, f"phase2-file:{tenant}:{file}")
            existing = connection.execute(
                "SELECT sha256 FROM frontdesk.assets WHERE tenant_id = %s AND id = %s",
                (tenant, file),
            ).fetchone()
            if existing:
                if existing["sha256"] != fingerprint:
                    raise AppError("IDEMPOTENCY_CONFLICT", "This row already contains a file.", 409)
            else:
                mime_type = (
                    EMAIL_BODY_MIME
                    if email_body
                    else MIME_BY_EXT[PurePath(descriptor["name"]).suffix.casefold()]
                )
                kind = manifest["kind"]
                try:
                    self.storage.write(tenant, file, content)
                except OSError as exc:
                    raise AppError(
                        "ASSET_STORAGE", "The document could not be stored.", 503
                    ) from exc
                connection.execute(
                    """INSERT INTO frontdesk.assets
                       (tenant_id,id,kind,source_message_id,storage_backend,bucket,object_key,original_filename,
                        mime_type,byte_length,sha256,metadata,retention_expires_at)
                       SELECT id,%s,%s,%s,'local','phase2',%s,%s,%s,%s,%s,%s,
                              now() + candidate_retention_days * interval '1 day'
                       FROM frontdesk.tenants WHERE id = %s""",
                    (
                        file,
                        kind,
                        UUID(email_source["message_id"]) if email_source else None,
                        f"{tenant}/{file}",
                        descriptor["name"],
                        mime_type,
                        len(content),
                        fingerprint,
                        Jsonb(
                            {
                                "phase2_batch": str(batch),
                                "status": "queued",
                                "member_id": str(actor),
                                "additional_details": descriptor.get("additional_details", ""),
                                "replacement_opening_id": manifest.get("opening_id"),
                                "email_source": manifest.get("email_source"),
                            }
                        ),
                        tenant,
                    ),
                )
                enqueue(
                    connection,
                    tenant,
                    "index_jd" if kind == "jd" else "match_cv",
                    f"parse:{file}",
                    {"action": "parse", "file": str(file)},
                )
        return self.batch(tenant, batch)

    def details(self, tenant: UUID, file: UUID) -> Row:
        with self.database.transaction() as connection:
            row = read_asset(connection, tenant, file)
        metadata = row["metadata"]
        return {
            "id": file,
            "kind": row["kind"],
            "name": row["original_filename"],
            "batch_id": metadata.get("phase2_batch"),
            "page_count": len(metadata.get("pages", [])),
            "phone_e164": (
                normalize_phone((metadata.get("facts") or {}).get("phone") or "") or None
                if row["kind"] == "cv"
                else None
            ),
            "experience": (
                documented_experience(metadata.get("facts")) if row["kind"] == "cv" else None
            ),
            **{
                field: metadata.get(field)
                for field in (
                    "status",
                    "code",
                    "retryable",
                    "facts",
                    "pages",
                    "revision_id",
                    "opening_id",
                    "contact_needed",
                    "email_source",
                    "candidate_notes",
                    "candidate_note_answers",
                    "secondary_email",
                    "sender_email",
                    "matched_email",
                    "duplicate_revision_id",
                    "hr_details",
                )
            },
        }

    def retry(self, tenant: UUID, file: UUID) -> Row:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            asset = read_asset(connection, tenant, file, for_update=True)
            if asset["metadata"].get("retryable") is True:
                failed_job = asset["metadata"].get("failed_job") or f"parse:{file}"
                if failed_job.startswith(GRADES_PREFIX):
                    queued = retry_failed_grades(
                        connection, tenant, UUID(failed_job.removeprefix(GRADES_PREFIX))
                    )
                else:
                    queued = requeue(connection, tenant, failed_job)
                if queued:
                    if failed_job.startswith("publish:"):
                        status = "publishing"
                    elif failed_job.startswith(
                        ("index-cv:", "retrieve-cv:", "rematch-cv:", GRADES_PREFIX)
                    ):
                        status = "matching"
                    else:
                        status = "queued"
                    update_asset(
                        connection, tenant, file, status=status, code=None, retryable=False
                    )
                elif failed_job.startswith(GRADES_PREFIX):
                    # A rematch already regraded them, so nothing is left to retry.
                    update_asset(connection, tenant, file, code=None, retryable=False)
        return self.details(tenant, file)


def descriptor_issue(file: Row, *, email_body: bool = False) -> str | None:
    if file["size"] == 0:
        return "EMPTY_DOCUMENT"
    if file["size"] > MAX_BYTES:
        return "FILE_SIZE"
    if email_body:
        return None if file["name"] == "Email application.txt" else "UNSUPPORTED_FILE"
    if PurePath(file["name"]).suffix.casefold() not in MIME_BY_EXT:
        return "UNSUPPORTED_FILE"
    return None
