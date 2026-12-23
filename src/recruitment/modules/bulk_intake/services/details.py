from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import enqueue, missing, update_asset
from recruitment.modules.bulk_intake.schemas.batch import CandidateDetails
from recruitment.modules.bulk_intake.services.candidates import existing_contact
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.candidates.models.profiles import normalize_phone
from recruitment.modules.document_processing.schemas.documents import DocumentFacts


def save_details(
    database: SharedDatabase, hr: ActorIdentity, revision: UUID, details: CandidateDetails
) -> Row:
    tenant = hr.tenant_id
    with database.transaction() as connection:
        lock(connection, f"phase2-tenant:{tenant}")
        actor = ensure_member(connection, hr)
        row = connection.execute(
            """SELECT r.*,a.metadata,c.email AS candidate_email,c.full_name
               FROM frontdesk.resume_revisions r
               JOIN frontdesk.assets a ON (a.tenant_id,a.id)=(r.tenant_id,r.source_asset_id)
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
               WHERE r.tenant_id=%s AND r.id=%s AND a.deleted_at IS NULL
                 AND a.kind='cv'
                 AND (a.retention_expires_at IS NULL OR a.retention_expires_at>now())
                 AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
               FOR UPDATE OF a,c""",
            (tenant, revision),
        ).fetchone()
        if not row:
            raise missing()
        if (
            row["metadata"].get("revision_id") != str(revision)
            or row["metadata"].get("status") != "ready"
            or not row["is_searchable"]
        ):
            raise AppError("CV_NOT_READY", "Open the current CV after matching finishes.", 409)
        if (
            details.job_revision_id
            and not connection.execute(
                "SELECT 1 FROM frontdesk.job_revisions WHERE tenant_id=%s AND id=%s",
                (tenant, details.job_revision_id),
            ).fetchone()
        ):
            raise missing()
        document = row["extracted_data"]
        facts = DocumentFacts.model_validate(document["facts"])
        name = details.name.strip() if details.name else row["full_name"]
        email = details.email.casefold() if details.email else row["candidate_email"]
        if row["candidate_email"] and email != row["candidate_email"]:
            raise AppError(
                "CONTACT_ALREADY_SET", "The candidate's email is already confirmed.", 409
            )
        if email and email != row["candidate_email"]:
            existing = existing_contact(connection, tenant, email)
            if existing and existing["id"] != row["candidate_id"]:
                raise AppError("IDENTITY_CONFLICT", "This email belongs to another candidate.", 409)
        phone = normalize_phone(details.phone) if details.phone else facts.phone
        if details.phone and not phone:
            raise AppError("INVALID_PHONE", "Enter a valid phone number with its country code.")
        saved = dict(document.get("hr_details") or {})
        relevant = dict(saved.get("relevant_months") or {})
        if details.total_months is not None:
            saved["total_months"] = details.total_months
        if details.relevant_months is not None:
            relevant[str(details.job_revision_id)] = details.relevant_months
        if relevant:
            saved["relevant_months"] = relevant
        if saved.get("total_months") is not None and any(
            months > saved["total_months"] for months in relevant.values()
        ):
            raise AppError("INVALID_EXPERIENCE", "Relevant experience exceeds total experience.")
        if details.note.strip():
            saved["note"] = details.note.strip()
        if details.current_city is not None:
            saved["current_city"] = details.current_city.strip()
        if details.current_state is not None:
            saved["current_state"] = details.current_state.strip()
        updated = facts.model_copy(update={"email": email, "phone": phone, "name": name})
        if saved == (document.get("hr_details") or {}) and updated == facts:
            return {"revision_id": revision, "status": "ready"}
        next_revision = uuid4()
        document = {**document, "facts": updated.model_dump(mode="json"), "hr_details": saved}
        connection.execute(
            """UPDATE frontdesk.candidates SET email=%s,full_name=%s,updated_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (email, name, tenant, row["candidate_id"]),
        )
        connection.execute(
            """UPDATE frontdesk.resume_revisions SET is_searchable=false
               WHERE tenant_id=%s AND candidate_id=%s AND is_searchable""",
            (tenant, row["candidate_id"]),
        )
        connection.execute(
            """INSERT INTO frontdesk.resume_revisions (tenant_id,id,candidate_id,source_asset_id,
                   revision,extraction_status,extractor_version,extracted_data,extracted_at)
               SELECT %s,%s,%s,%s,coalesce(max(revision),0)+1,
                      'ready','recruiter-reviewed-v1',%s,now()
               FROM frontdesk.resume_revisions WHERE tenant_id=%s AND candidate_id=%s""",
            (
                tenant,
                next_revision,
                row["candidate_id"],
                row["source_asset_id"],
                Jsonb(document),
                tenant,
                row["candidate_id"],
            ),
        )
        update_asset(
            connection,
            tenant,
            row["source_asset_id"],
            revision_id=str(next_revision),
            facts=updated.model_dump(mode="json"),
            hr_details=saved,
            status="matching",
            contact_needed=email is None,
            identity={"name": name, "email": email},
            code=None,
            retryable=False,
        )
        enqueue(
            connection,
            tenant,
            "match_cv",
            f"index-cv:{next_revision}",
            {
                "action": "index_cv",
                "revision": str(next_revision),
                "file": str(row["source_asset_id"]),
            },
        )
        append(
            connection,
            AuditEvent(
                next_revision,
                tenant,
                actor,
                "phase2.cv.details_confirmed",
                "resume_revision",
                next_revision,
                {"previous_revision": str(revision)},
            ),
        )
    return {"revision_id": next_revision, "status": "matching"}
