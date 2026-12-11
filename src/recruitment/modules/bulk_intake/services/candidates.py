from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import enqueue, read_asset, update_asset
from recruitment.modules.bulk_intake.schemas.batch import ConfirmIdentity
from recruitment.modules.document_processing.schemas.documents import DocumentFacts
from recruitment.modules.jd_indexing.services.publication import data_payload


class CandidateIntake:
    def __init__(self, database: SharedDatabase) -> None:
        self.database = database

    def confirm(self, tenant: UUID, file: UUID, identity: ConfirmIdentity) -> UUID:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            asset = read_asset(connection, tenant, file, for_update=True)
            metadata = asset["metadata"]
            if metadata.get("status") == "archived":
                raise AppError("DOCUMENT_ARCHIVED", "This CV has been archived.", 409)
            if asset["kind"] != "cv":
                raise AppError("WRONG_DOCUMENT_TYPE", "Select a CV file.")
            if metadata.get("revision_id"):
                current = metadata.get("identity", {})
                if current != {"name": identity.name.strip(), "email": identity.email.casefold()}:
                    raise AppError(
                        "IDENTITY_CONFIRMED", "Identity has already been confirmed.", 409
                    )
                return UUID(metadata["revision_id"])
            if metadata.get("status") != "identity_review":
                raise AppError("CV_NOT_READY", "Wait for the CV to be parsed.", 409)
            facts = DocumentFacts.model_validate(metadata["facts"])
            name, email = identity.name.strip(), identity.email.casefold()
            lock(connection, f"phase2-candidate:{tenant}:{email}")
            candidate = connection.execute(
                """INSERT INTO frontdesk.candidates (tenant_id,email,full_name,retention_expires_at)
                   SELECT id,%s,%s,now() + candidate_retention_days * interval '1 day'
                   FROM frontdesk.tenants WHERE id=%s
                   ON CONFLICT (tenant_id,email) DO UPDATE
                   SET full_name=COALESCE(candidates.full_name, EXCLUDED.full_name),
                       retention_expires_at=GREATEST(candidates.retention_expires_at,
                                                    EXCLUDED.retention_expires_at),
                       updated_at=now()
                   RETURNING id, full_name""",
                (email, name, tenant),
            ).fetchone()
            if not candidate:
                raise AppError("PHASE2_NOT_FOUND", "Candidate could not be created.", 404)
            if candidate["full_name"] and candidate["full_name"].casefold() != name.casefold():
                raise AppError(
                    "IDENTITY_CONFLICT", "This email belongs to a different candidate name.", 409
                )
            revision = uuid4()
            facts = facts.model_copy(update={"name": name, "email": email})
            connection.execute(
                """INSERT INTO frontdesk.resume_revisions
                   (tenant_id,id,candidate_id,source_asset_id,revision,extraction_status,
                    extractor_version,extracted_data,extracted_at)
                   SELECT %s,%s,%s,%s,coalesce(max(revision),0)+1,
                          'ready','document-facts-v1',%s,now()
                   FROM frontdesk.resume_revisions WHERE tenant_id=%s AND candidate_id=%s""",
                (
                    tenant,
                    revision,
                    candidate["id"],
                    file,
                    Jsonb(data_payload(facts, metadata["pages"])),
                    tenant,
                    candidate["id"],
                ),
            )
            update_asset(
                connection,
                tenant,
                file,
                status="matching",
                revision_id=str(revision),
                identity={"name": name, "email": email},
                facts=facts.model_dump(mode="json"),
            )
            enqueue(
                connection,
                tenant,
                "match_cv",
                f"index-cv:{revision}",
                {"action": "index_cv", "revision": str(revision), "file": str(file)},
            )
            return revision
