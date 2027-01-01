from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import (
    enqueue,
    missing,
    read_asset,
    update_asset,
)
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.cv_matching.adapters.embeddings import EMBEDDING_VERSION
from recruitment.modules.cv_matching.models.match_runs import match_runs
from recruitment.modules.document_processing.schemas.documents import DocumentFacts
from recruitment.modules.jd_indexing.schemas.catalog import OpeningFormInput, OpeningStatusChange


def data_payload(facts: DocumentFacts, pages: list[Row]) -> Row:
    return {"facts": facts.model_dump(mode="json"), "pages": pages}


def create_draft(
    connection: Connection, tenant: UUID, file: UUID, metadata: Row, facts: DocumentFacts
) -> None:
    target = metadata.get("replacement_opening_id")
    opening, revision = UUID(target) if target else uuid4(), uuid4()
    actor = UUID(metadata["member_id"])
    version = 1
    form = None
    if target:
        lock(connection, f"phase2-opening:{tenant}:{opening}")
        current = current_job(connection, tenant, opening)
        if current["opening_status"] not in {"draft", "open"}:
            raise AppError("OPENING_CLOSED", "Reopen this opening before replacing its JD.", 409)
        version = current["revision"] + 1
        form = current["extracted_data"].get("opening_form")
    else:
        connection.execute(
            """INSERT INTO frontdesk.job_openings (tenant_id,id,owner_member_id,title)
               VALUES (%s,%s,%s,%s)""",
            (tenant, opening, actor, facts.title),
        )
    description = "\n\n".join(page["text"] for page in metadata["pages"] if page["text"])
    conflicts = []
    if form:
        minimum = form["minimum_months"]
        if (
            minimum is not None
            and facts.minimum_months is not None
            and minimum != facts.minimum_months
        ):
            conflicts.append(
                "The form and the document disagree on minimum experience: "
                f"{minimum / 12:.3g} and {facts.minimum_months / 12:.3g} years. "
                "Check the required experience before publishing."
            )
        facts = facts.model_copy(
            update={
                "title": form["title"].strip(),
                "minimum_months": minimum if minimum is not None else facts.minimum_months,
                "required": list(
                    dict.fromkeys([*facts.required, *_requirements(form["requirements"])])
                )[:80],
            }
        )
        description = f"{form['description']}\n\n{description}"
    note_facts = metadata.get("job_note_facts")
    if note_facts:
        minimum = note_facts["minimum_months"]
        if (
            minimum is not None
            and facts.minimum_months is not None
            and minimum != facts.minimum_months
        ):
            conflicts.append("The supplemental notes and JD disagree about required experience.")
        facts = facts.model_copy(
            update={
                "minimum_months": facts.minimum_months
                if facts.minimum_months is not None
                else minimum,
                "required": list(dict.fromkeys([*facts.required, *note_facts["required"]]))[:80],
                "preferred": list(dict.fromkeys([*facts.preferred, *note_facts["preferred"]]))[:80],
            }
        )
    extracted = data_payload(facts, metadata["pages"])
    extracted["additional_details"] = (metadata.get("additional_details") or "").strip()
    extracted.update(opening_form=form, conflicts=conflicts, job_note_facts=note_facts)
    connection.execute(
        """INSERT INTO frontdesk.job_revisions
           (tenant_id,id,opening_id,source_asset_id,authored_by_member_id,revision,
            description_text,extracted_data,extractor_version,shortlist_threshold)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'document-facts-v1',75)""",
        (
            tenant,
            revision,
            opening,
            file,
            actor,
            version,
            description,
            Jsonb(extracted),
        ),
    )
    update_asset(
        connection,
        tenant,
        file,
        **metadata,
        status="draft" if conflicts else "publishing",
        opening_id=str(opening),
        revision_id=str(revision),
    )
    if not conflicts:
        queue_publication(connection, tenant, revision, file)


def _requirements(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()][:80]


def queue_publication(
    connection: Connection, tenant: UUID, revision: UUID, file: UUID | None
) -> None:
    enqueue(
        connection,
        tenant,
        "index_jd",
        f"publish:{revision}",
        {"action": "publish", "revision": str(revision), "file": str(file) if file else None},
    )


class JobIndex:
    def __init__(self, database: SharedDatabase) -> None:
        self.database = database

    def create_form(self, identity: ActorIdentity, payload: OpeningFormInput) -> Row:
        tenant, opening = identity.tenant_id, payload.id
        form = payload.model_dump(mode="json")
        revision = uuid4()
        with self.database.transaction() as connection:
            member = ensure_member(connection, identity)
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            existing = connection.execute(
                """SELECT extracted_data FROM frontdesk.job_revisions
                   WHERE tenant_id=%s AND opening_id=%s AND revision=1""",
                (tenant, opening),
            ).fetchone()
            if existing:
                if existing["extracted_data"].get("opening_form") != form:
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT", "This opening has already been saved.", 409
                    )
                return {"id": opening}
            title = payload.title.strip()
            facts = DocumentFacts(
                title=title,
                summary=payload.description.strip(),
                name=None,
                email=None,
                phone=None,
                roles=[title],
                responsibilities=[],
                skills=[],
                certifications=[],
                education=[],
                achievements=[],
                required=_requirements(payload.requirements),
                preferred=[],
                minimum_months=payload.minimum_months,
                relevant_months=None,
                employment=[],
                projects=[],
                missing=[],
            )
            connection.execute(
                """INSERT INTO frontdesk.job_openings (tenant_id,id,owner_member_id,title)
                   VALUES (%s,%s,%s,%s)""",
                (tenant, opening, member, title),
            )
            connection.execute(
                """INSERT INTO frontdesk.job_revisions
                     (tenant_id,id,opening_id,authored_by_member_id,revision,description_text,
                      extracted_data,extractor_version,shortlist_threshold)
                   VALUES (%s,%s,%s,%s,1,%s,%s,'opening-form-v1',75)""",
                (
                    tenant,
                    revision,
                    opening,
                    member,
                    payload.description,
                    Jsonb(
                        {
                            **data_payload(facts, []),
                            "opening_form": form,
                            "additional_details": payload.requirements,
                        }
                    ),
                ),
            )
            if not payload.has_attachment:
                queue_publication(connection, tenant, revision, None)
        return {"id": opening}

    def draft(self, tenant: UUID, opening: UUID) -> Row:
        with self.database.transaction() as connection:
            row = current_job(connection, tenant, opening)
            facts = row["extracted_data"].get("facts")
            if not isinstance(facts, dict):
                raise missing()
            publication = None
            if row["published_at"] is None:
                publication = connection.execute(
                    """SELECT status,last_error_code FROM frontdesk.workflow_jobs
                       WHERE tenant_id=%s AND dedupe_key=%s""",
                    (tenant, f"phase2:publish:{row['id']}"),
                ).fetchone()
            runs = match_runs(connection, tenant, row["id"])
            return {
                "id": opening,
                "title": row["title"],
                "revision_id": row["id"],
                "published": row["published_at"] is not None,
                "opening_status": row["opening_status"],
                "archived": row["opening_status"] == "archived",
                "publication_job": publication,
                "facts": facts,
                "additional_details": row["extracted_data"].get("additional_details", ""),
                "opening_form": row["extracted_data"].get("opening_form"),
                "conflicts": row["extracted_data"].get("conflicts", []),
                "pages": row["extracted_data"].get("pages", []),
                "file_id": row["source_asset_id"],
                "match_run": runs[0] if runs else None,
            }

    def change_status(
        self, identity: ActorIdentity, opening: UUID, payload: OpeningStatusChange
    ) -> Row:
        tenant, target = identity.tenant_id, payload.status
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            member = ensure_member(connection, identity)
            row = current_job(connection, tenant, opening)
            status = row["opening_status"]
            if row["id"] != payload.revision_id:
                raise AppError("STALE_JD", "Reload the latest JD revision.", 409)
            if status not in {"open", "closed"}:
                raise AppError(
                    "OPENING_STATUS", "Publish the opening before changing its status.", 409
                )
            if target == status:
                return {"opening_status": status}
            if (
                target == "closed"
                and connection.execute(
                    """SELECT 1 FROM frontdesk.screenings WHERE tenant_id=%s AND opening_id=%s
                   AND status IN ('invited','booked','in_progress','awaiting_rebooking') LIMIT 1""",
                    (tenant, opening),
                ).fetchone()
            ):
                raise AppError(
                    "OPENING_ACTIVE_SCREENINGS",
                    "Finish or cancel the active screenings before closing this opening.",
                    409,
                )
            connection.execute(
                """UPDATE frontdesk.job_openings SET status=%s, updated_at=now()
                   WHERE tenant_id=%s AND id=%s""",
                (target, tenant, opening),
            )
            event = uuid4()
            append(
                connection,
                AuditEvent(
                    event,
                    tenant,
                    member,
                    "opening.status_changed",
                    "job_opening",
                    opening,
                    {"from": status, "to": target, "revision_id": str(row["id"])},
                ),
            )
            if target == "open":
                published = connection.execute(
                    """SELECT id FROM frontdesk.job_revisions WHERE tenant_id=%s AND opening_id=%s
                       AND is_searchable AND published_at IS NOT NULL""",
                    (tenant, opening),
                ).fetchone()
                if published:
                    enqueue(
                        connection,
                        tenant,
                        "match_new_jd",
                        f"reopen:{event}",
                        {
                            "action": "retrieve_jd",
                            "revision": str(published["id"]),
                            "rematch": True,
                        },
                    )
            return {"opening_status": target}

    def revise(
        self,
        tenant: UUID,
        opening: UUID,
        revision: UUID,
        actor: UUID,
        facts: DocumentFacts,
        additional_details: str | None = None,
    ) -> UUID:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            row = current_job(connection, tenant, opening)
            if row["opening_status"] == "archived":
                raise AppError("DOCUMENT_ARCHIVED", "This job description has been archived.", 409)
            if row["opening_status"] == "closed":
                raise AppError("OPENING_CLOSED", "Reopen this opening before editing its JD.", 409)
            if row["id"] != revision:
                raise AppError("STALE_JD", "Reload the latest JD revision.", 409)
            next_revision = uuid4()
            extracted = {**row["extracted_data"], "facts": facts.model_dump(mode="json")}
            if additional_details is not None:
                extracted["additional_details"] = additional_details.strip()
            connection.execute(
                """INSERT INTO frontdesk.job_revisions
                   (tenant_id,id,opening_id,source_asset_id,authored_by_member_id,revision,
                    description_text,extracted_data,extractor_version,shortlist_threshold)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'recruiter-reviewed-v1',75)""",
                (
                    tenant,
                    next_revision,
                    opening,
                    row["source_asset_id"],
                    actor,
                    row["revision"] + 1,
                    row["description_text"],
                    Jsonb(extracted),
                ),
            )
            if row["source_asset_id"]:
                update_asset(
                    connection,
                    tenant,
                    row["source_asset_id"],
                    status="draft",
                    revision_id=str(next_revision),
                    facts=facts.model_dump(mode="json"),
                )
            return next_revision

    def publish(self, tenant: UUID, opening: UUID, revision: UUID) -> Row:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            row = current_job(connection, tenant, opening)
            if row["opening_status"] == "archived":
                raise AppError("DOCUMENT_ARCHIVED", "This job description has been archived.", 409)
            if row["opening_status"] == "closed":
                raise AppError(
                    "OPENING_CLOSED", "Reopen this opening before publishing its JD.", 409
                )
            if row["id"] != revision:
                raise AppError("STALE_JD", "Reload the latest JD revision.", 409)
            if row["published_at"] is None:
                queue_publication(connection, tenant, revision, row["source_asset_id"])
                connection.execute(
                    """UPDATE frontdesk.workflow_jobs SET status='queued', attempt_count=0,
                             completed_at=NULL, run_at=now(), updated_at=now()
                       WHERE tenant_id=%s AND dedupe_key=%s AND status='failed'""",
                    (tenant, f"phase2:publish:{revision}"),
                )
                if row["source_asset_id"]:
                    update_asset(
                        connection, tenant, row["source_asset_id"], status="publishing", code=None
                    )
            return {
                "opening_id": opening,
                "revision_id": revision,
                "status": "published" if row["published_at"] else "publishing",
            }


def current_job(connection: Connection, tenant: UUID, opening: UUID) -> Row:
    row = connection.execute(
        """SELECT j.*, o.status AS opening_status,
                  coalesce(j.extracted_data->'facts'->>'title', o.title) AS title
           FROM frontdesk.job_revisions j
           JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
           WHERE j.tenant_id=%s AND j.opening_id=%s
           ORDER BY j.revision DESC LIMIT 1""",
        (tenant, opening),
    ).fetchone()
    if not row:
        raise missing()
    return row


def finish_publication(
    connection: Connection, tenant: UUID, revision: UUID, row: Row, search: str, vector: str
) -> None:
    opening = row["opening_id"]
    lock(connection, f"phase2-opening:{tenant}:{opening}")
    current = current_job(connection, tenant, opening)
    if current["id"] != revision or current["opening_status"] == "archived":
        return
    if current["published_at"] is not None:
        return
    first = connection.execute(
        """SELECT NOT EXISTS (SELECT 1 FROM frontdesk.job_revisions
           WHERE tenant_id=%s AND opening_id=%s AND published_at IS NOT NULL) AS first""",
        (tenant, opening),
    ).fetchone()
    connection.execute(
        """UPDATE frontdesk.job_revisions SET is_searchable=false
           WHERE tenant_id=%s AND opening_id=%s AND is_searchable""",
        (tenant, opening),
    )
    facts = DocumentFacts.model_validate(row["extracted_data"]["facts"])
    connection.execute(
        """UPDATE frontdesk.job_revisions SET search_text=%s,
           embedding=%s::vector,embedding_model=%s,published_at=now(),is_searchable=true
           WHERE tenant_id=%s AND id=%s""",
        (search, vector, EMBEDDING_VERSION, tenant, revision),
    )
    connection.execute(
        """UPDATE frontdesk.job_openings SET title=%s,
           status=CASE WHEN status='closed' THEN status ELSE 'open' END,
           opened_at=coalesce(opened_at,now()),updated_at=now()
           WHERE tenant_id=%s AND id=%s""",
        (facts.title, tenant, opening),
    )
    if row["source_asset_id"]:
        read_asset(connection, tenant, row["source_asset_id"])
        update_asset(connection, tenant, row["source_asset_id"], status="published")
    if first and first["first"] and current["opening_status"] != "closed":
        enqueue(
            connection,
            tenant,
            "match_new_jd",
            f"match-jd:{revision}",
            {"action": "retrieve_jd", "revision": str(revision)},
        )
