from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from pydantic import EmailStr, TypeAdapter, ValidationError

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import enqueue, read_asset, update_asset
from recruitment.modules.bulk_intake.schemas.batch import ConfirmIdentity
from recruitment.modules.candidates.models.profiles import (
    extend_retention,
    normalize_email,
    normalize_phone,
)
from recruitment.modules.document_processing.schemas.documents import DocumentFacts
from recruitment.modules.jd_indexing.services.publication import data_payload

EMAIL = TypeAdapter(EmailStr)


def existing_contact(connection: Connection, tenant: UUID, email: str) -> Row | None:
    return connection.execute(
        """SELECT id,full_name,email FROM frontdesk.candidates
           WHERE tenant_id=%s AND email=%s FOR UPDATE""",
        (tenant, email),
    ).fetchone()


def email_contacts(
    connection: Connection,
    tenant: UUID,
    sender: str,
    secondary: str | None,
    phone: str,
) -> list[Row]:
    emails = list({value for value in (sender, secondary) if value})
    digits = phone.lstrip("+")
    variants = [digits, digits[2:]] if digits.startswith("91") and len(digits) == 12 else [digits]
    return connection.execute(
        """SELECT c.id,c.full_name,c.email,c.phone_e164,
                  coalesce(c.phone_e164,latest.phone) AS known_phone,
                  (c.email=%s OR EXISTS (
                      SELECT 1 FROM frontdesk.resume_revisions r
                      WHERE (r.tenant_id,r.candidate_id)=(c.tenant_id,c.id)
                        AND (LOWER(r.extracted_data->>'secondary_email')=%s
                          OR r.extracted_data->'contact_aliases' ? %s)
                  )) AS sender_known,
                  (c.email=ANY(%s) OR EXISTS (
                      SELECT 1 FROM frontdesk.resume_revisions r
                      WHERE (r.tenant_id,r.candidate_id)=(c.tenant_id,c.id)
                        AND (LOWER(r.extracted_data->>'secondary_email')=ANY(%s)
                          OR r.extracted_data->'contact_aliases' ?| %s
                          OR LOWER(r.extracted_data->'facts'->>'email')=ANY(%s))
                  )) AS email_match
           FROM frontdesk.candidates c
           LEFT JOIN LATERAL (
               SELECT coalesce(r.extracted_data->>'contact_phone',
                       r.extracted_data->'facts'->>'phone') AS phone
               FROM frontdesk.resume_revisions r
               WHERE (r.tenant_id,r.candidate_id)=(c.tenant_id,c.id)
               ORDER BY r.revision DESC LIMIT 1
           ) latest ON true
           WHERE c.tenant_id=%s
             AND (c.email=ANY(%s) OR EXISTS (
                 SELECT 1 FROM frontdesk.resume_revisions r
                 WHERE (r.tenant_id,r.candidate_id)=(c.tenant_id,c.id)
                   AND (LOWER(r.extracted_data->>'secondary_email')=ANY(%s)
                     OR r.extracted_data->'contact_aliases' ?| %s
                     OR LOWER(r.extracted_data->'facts'->>'email')=ANY(%s))
             ) OR (%s<>'' AND regexp_replace(
                 coalesce(c.phone_e164,latest.phone,''),'[^0-9]','','g')=ANY(%s)))
           FOR UPDATE OF c""",
        (
            sender,
            sender,
            sender,
            emails,
            emails,
            emails,
            emails,
            tenant,
            emails,
            emails,
            emails,
            emails,
            digits,
            variants,
        ),
    ).fetchall()


def route_to_identity_review(
    connection: Connection,
    tenant: UUID,
    file: UUID,
    metadata: Row,
    facts: DocumentFacts,
    source: Row,
    secondary: str | None,
    matched: Row | None,
) -> None:
    update_asset(
        connection,
        tenant,
        file,
        **{
            **metadata,
            "status": "identity_review",
            "code": "IDENTITY_CONFLICT",
            "contact_needed": True,
            "secondary_email": secondary,
            "sender_email": source["sender"],
            "matched_candidate_id": str(matched["id"]) if matched else None,
            "matched_email": matched["email"] if matched else None,
            "facts": facts.model_copy(update={"email": source["sender"]}).model_dump(mode="json"),
        },
    )
    connection.execute(
        """UPDATE frontdesk.email_threads SET intake_status='identity_review',
                  identity_conflict_note='Review matching email addresses and phone.'
           WHERE tenant_id=%s AND id=%s""",
        (tenant, source["thread_id"]),
    )


def matched_candidate(
    connection: Connection, tenant: UUID, metadata: Row, sender: str
) -> Row | None:
    if not metadata.get("matched_candidate_id"):
        return existing_contact(connection, tenant, sender)
    return connection.execute(
        """SELECT id,full_name,email FROM frontdesk.candidates
           WHERE tenant_id=%s AND id=%s FOR UPDATE""",
        (tenant, UUID(metadata["matched_candidate_id"])),
    ).fetchone()


def register_cv(
    connection: Connection,
    tenant: UUID,
    file: UUID,
    metadata: Row,
    facts: DocumentFacts,
    identity: ConfirmIdentity | None = None,
) -> UUID | None:
    name = (identity.name if identity else facts.name or "").strip() or None
    email: str | None = identity.email.casefold() if identity and identity.email else None
    if identity is None and facts.email and name:
        try:
            proposed_email = EMAIL.validate_python(facts.email).casefold()
        except ValidationError:
            proposed_email = ""
        if proposed_email and any(
            proposed_email in page["text"].casefold() for page in metadata["pages"]
        ):
            email = proposed_email
    source = metadata.get("email_source")
    secondary = None
    phone = normalize_phone(facts.phone or "")
    aliases: list[str] = []
    if source:
        secondary = normalize_email(metadata.get("secondary_email") or facts.email or "") or None
        if secondary and not any(
            secondary in page["text"].casefold() for page in metadata["pages"]
        ):
            secondary = None
        email = source["sender"]
        if secondary == email:
            secondary = None
        contacts = email_contacts(connection, tenant, email, secondary, phone)
        candidate = contacts[0] if len(contacts) == 1 else None
        if identity:
            candidate = matched_candidate(connection, tenant, metadata, email)
            owner = existing_contact(connection, tenant, email)
            if identity.decision == "new_candidate":
                if owner:
                    raise AppError(
                        "IDENTITY_CONFLICT",
                        "The sender's email already belongs to a candidate.",
                        409,
                    )
                candidate = None
                if secondary and email_contacts(connection, tenant, secondary, None, ""):
                    secondary = None
            elif not candidate:
                raise AppError(
                    "IDENTITY_CONFLICT", "No single existing candidate matches this CV.", 409
                )
            elif identity.decision == "keep_existing":
                if candidate["email"] and candidate["email"] != email:
                    aliases.append(email)
                    email = candidate["email"]
            elif candidate["email"] != email:
                if owner:
                    raise AppError(
                        "IDENTITY_CONFLICT",
                        "The sender's email already belongs to a candidate.",
                        409,
                    )
                if candidate["email"]:
                    aliases.append(candidate["email"])
                connection.execute(
                    """UPDATE frontdesk.candidates
                       SET email=%s,email_verified_at=NULL,updated_at=now()
                       WHERE tenant_id=%s AND id=%s""",
                    (email, tenant, candidate["id"]),
                )
        elif contacts:
            known_phone = normalize_phone(candidate["known_phone"] or "") if candidate else ""
            name_agrees = bool(
                candidate
                and name
                and candidate["full_name"]
                and candidate["full_name"].casefold() == name.casefold()
            )
            phone_agrees = bool(phone and phone == known_phone)
            conflict = (
                not candidate
                or not candidate["email_match"]
                or (phone and known_phone and not phone_agrees)
                or (candidate["full_name"] and name and not name_agrees and not phone_agrees)
                or (candidate["email"] != email and not (phone_agrees or name_agrees))
                # Only HR may attach a CV from an unknown address to an existing candidate.
                or (
                    candidate["email"]
                    and candidate["email"] != email
                    and not candidate["sender_known"]
                )
            )
            if conflict:
                route_to_identity_review(
                    connection, tenant, file, metadata, facts, source, secondary, candidate
                )
                return None
            if candidate and candidate["email"] and candidate["email"] != email:
                email = candidate["email"]
        if secondary:
            aliases.append(secondary)
    else:
        candidate = existing_contact(connection, tenant, email) if email else None
        if email and not candidate:
            contacts = [
                contact
                for contact in email_contacts(connection, tenant, email, None, phone)
                if contact["email_match"]
            ]
            if len(contacts) == 1 and contacts[0]["email"] != email:
                contact = contacts[0]
                known_phone = normalize_phone(contact["known_phone"] or "")
                if (not phone or not known_phone or phone == known_phone) and (
                    not contact["full_name"]
                    or not name
                    or contact["full_name"].casefold() == name.casefold()
                ):
                    candidate = contact
                    secondary, email = email, contact["email"]
                    aliases = [secondary]
    if (
        candidate
        and candidate["full_name"]
        and name
        and (candidate["full_name"].casefold() != name.casefold())
        and not source
    ):
        if identity:
            raise AppError("IDENTITY_CONFLICT", "This email belongs to a different candidate.", 409)
        candidate, email = None, None

    if candidate:
        candidate_id = candidate["id"]
        connection.execute(
            """UPDATE frontdesk.candidates SET full_name=coalesce(full_name,%s), updated_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (name, tenant, candidate_id),
        )
        extend_retention(connection, tenant, candidate_id)
        if source:
            duplicate = connection.execute(
                """SELECT r.id FROM frontdesk.resume_revisions r
                   JOIN frontdesk.assets a ON (a.tenant_id,a.id)=(r.tenant_id,r.source_asset_id)
                   JOIN frontdesk.assets incoming ON incoming.tenant_id=a.tenant_id
                   WHERE r.tenant_id=%s AND r.candidate_id=%s AND incoming.id=%s
                     AND a.sha256=incoming.sha256 AND a.deleted_at IS NULL
                     AND r.extraction_status='ready'
                     AND coalesce(a.metadata->>'status','') NOT IN ('archived','deleted','rejected')
                   ORDER BY r.revision DESC LIMIT 1""",
                (tenant, candidate_id, file),
            ).fetchone()
            if duplicate:
                update_asset(
                    connection,
                    tenant,
                    file,
                    **{
                        **metadata,
                        "status": "duplicate",
                        "duplicate_revision_id": str(duplicate["id"]),
                        "code": "DUPLICATE_CV",
                    },
                )
                connection.execute(
                    """UPDATE frontdesk.email_threads SET candidate_id=%s,intake_status='ready'
                       WHERE tenant_id=%s AND id=%s""",
                    (candidate_id, tenant, source["thread_id"]),
                )
                duplicate_revision: UUID = duplicate["id"]
                return duplicate_revision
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
                    "secondary_email": secondary,
                    "contact_phone": phone,
                    "contact_aliases": aliases,
                    "email_source": source,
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
            "secondary_email": secondary,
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
    if source:
        connection.execute(
            """UPDATE frontdesk.email_threads SET candidate_id=%s,intake_status='matching'
               WHERE tenant_id=%s AND id=%s AND (candidate_id IS NULL OR candidate_id=%s)""",
            (candidate_id, tenant, source["thread_id"], candidate_id),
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
            name = identity.name.strip()
            revision_id = metadata.get("revision_id")
            if revision_id:
                if not identity.email:
                    raise AppError("CONTACT_NEEDED", "Enter the candidate's email.", 422)
                email = identity.email.casefold()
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
            registered = register_cv(connection, tenant, file, metadata, facts, identity)
            if registered is None:
                raise AppError("IDENTITY_CONFLICT", "Check the candidate's identity.", 409)
            return registered
