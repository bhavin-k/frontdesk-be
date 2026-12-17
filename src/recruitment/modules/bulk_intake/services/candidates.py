from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from pydantic import EmailStr, TypeAdapter, ValidationError

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import enqueue, read_asset, update_asset
from recruitment.modules.bulk_intake.schemas.batch import ConfirmIdentity
from recruitment.modules.document_processing.schemas.documents import DocumentFacts
from recruitment.modules.jd_indexing.services.publication import data_payload

EMAIL = TypeAdapter(EmailStr)


def existing_contact(connection: Connection, tenant: UUID, email: str) -> Row | None:
    return connection.execute(
        """SELECT id,full_name FROM frontdesk.candidates
           WHERE tenant_id=%s AND email=%s FOR UPDATE""",
        (tenant, email),
    ).fetchone()


def register_cv(
    connection: Connection,
    tenant: UUID,
    file: UUID,
    metadata: Row,
    facts: DocumentFacts,
    identity: ConfirmIdentity | None = None,
) -> UUID:
    name = (identity.name if identity else facts.name or "").strip() or None
    email: str | None = identity.email.casefold() if identity else None
    if identity is None and facts.email and name:
        try:
            proposed_email = EMAIL.validate_python(facts.email).casefold()
        except ValidationError:
            proposed_email = ""
        if proposed_email and any(
            proposed_email in page["text"].casefold() for page in metadata["pages"]
        ):
            email = proposed_email
    candidate = existing_contact(connection, tenant, email) if email else None
    if (
        candidate
        and candidate["full_name"]
        and name
        and (candidate["full_name"].casefold() != name.casefold())
    ):
        if identity:
            raise AppError("IDENTITY_CONFLICT", "This email belongs to a different candidate.", 409)
        candidate, email = None, None

    if candidate:
        candidate_id = candidate["id"]
        connection.execute(
            """UPDATE frontdesk.candidates
               SET full_name=coalesce(full_name,%s), updated_at=now(),
                   retention_expires_at=GREATEST(retention_expires_at,
                       now() + (SELECT candidate_retention_days FROM frontdesk.tenants
                                WHERE id=%s) * interval '1 day')
               WHERE tenant_id=%s AND id=%s""",
            (name, tenant, tenant, candidate_id),
        )
    else:
        candidate_id = uuid4()
        connection.execute(
            """INSERT INTO frontdesk.candidates
               (tenant_id,id,email,full_name,retention_expires_at)
               SELECT id,%s,%s,%s,now() + candidate_retention_days * interval '1 day'
               FROM frontdesk.tenants WHERE id=%s""",
            (candidate_id, email, name, tenant),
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
            candidate_id,
            file,
            Jsonb(
                {
                    **data_payload(facts, metadata["pages"]),
                    "candidate_notes": metadata.get("candidate_notes", ""),
                    "candidate_note_answers": metadata.get("candidate_note_answers", {}),
                }
            ),
            tenant,
            candidate_id,
        ),
    )
    update_asset(
        connection,
        tenant,
        file,
        **{
            **metadata,
            "facts": facts.model_dump(mode="json"),
            "status": "matching",
            "revision_id": str(revision),
            "identity": {"name": name, "email": email},
            "contact_needed": email is None,
        },
    )
    enqueue(
        connection,
        tenant,
        "match_cv",
        f"index-cv:{revision}",
        {"action": "index_cv", "revision": str(revision), "file": str(file)},
    )
    return revision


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
            name, email = identity.name.strip(), identity.email.casefold()
            revision_id = metadata.get("revision_id")
            if revision_id:
                revision = UUID(revision_id)
                if metadata.get("identity") == {"name": name, "email": email}:
                    return revision
                if not metadata.get("contact_needed"):
                    raise AppError(
                        "IDENTITY_CONFIRMED", "Identity has already been confirmed.", 409
                    )
                if existing_contact(connection, tenant, email):
                    raise AppError(
                        "IDENTITY_CONFLICT",
                        "This email belongs to a candidate already in Frontdesk.",
                        409,
                    )
                connection.execute(
                    """UPDATE frontdesk.candidates c SET email=%s,full_name=%s,updated_at=now()
                       FROM frontdesk.resume_revisions r WHERE r.tenant_id=%s AND r.id=%s
                         AND (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)""",
                    (email, name, tenant, revision),
                )
                update_asset(
                    connection,
                    tenant,
                    file,
                    contact_needed=False,
                    identity={"name": name, "email": email},
                )
                return revision
            if metadata.get("status") != "identity_review":
                raise AppError("CV_NOT_READY", "Wait for the CV to be parsed.", 409)
            facts = DocumentFacts.model_validate(metadata["facts"])
            return register_cv(connection, tenant, file, metadata, facts, identity)
