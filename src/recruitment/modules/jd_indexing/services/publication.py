from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import (
    enqueue,
    missing,
    read_asset,
    update_asset,
)
from recruitment.modules.cv_matching.adapters.embeddings import EMBEDDING_VERSION
from recruitment.modules.cv_matching.models.match_runs import match_runs
from recruitment.modules.document_processing.schemas.documents import DocumentFacts


def data_payload(facts: DocumentFacts, pages: list[Row]) -> Row:
    return {"facts": facts.model_dump(mode="json"), "pages": pages}


def create_draft(
    connection: Connection, tenant: UUID, file: UUID, metadata: Row, facts: DocumentFacts
) -> None:
    target = metadata.get("replacement_opening_id")
    opening, revision = UUID(target) if target else uuid4(), uuid4()
    actor = UUID(metadata["member_id"])
    version = 1
    if target:
        lock(connection, f"phase2-opening:{tenant}:{opening}")
        current = current_job(connection, tenant, opening)
        if current["opening_status"] not in {"draft", "open"}:
            raise AppError("OPENING_CLOSED", "Reopen this opening before replacing its JD.", 409)
        version = current["revision"] + 1
    else:
        connection.execute(
            """INSERT INTO frontdesk.job_openings (tenant_id,id,owner_member_id,title)
               VALUES (%s,%s,%s,%s)""",
            (tenant, opening, actor, facts.title),
        )
    description = "\n\n".join(page["text"] for page in metadata["pages"] if page["text"])
    extracted = data_payload(facts, metadata["pages"])
    extracted["additional_details"] = (metadata.get("additional_details") or "").strip()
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
        status="publishing",
        opening_id=str(opening),
        revision_id=str(revision),
    )
    queue_publication(connection, tenant, revision, file)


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
                "archived": row["opening_status"] == "archived",
                "publication_job": publication,
                "facts": facts,
                "additional_details": row["extracted_data"].get("additional_details", ""),
                "pages": row["extracted_data"].get("pages", []),
                "file_id": row["source_asset_id"],
                "match_run": runs[0] if runs else None,
            }

    def revise(
        self,
        tenant: UUID,
        opening: UUID,
        revision: UUID,
        actor: UUID,
        facts: DocumentFacts,
    ) -> UUID:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{tenant}")
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            row = current_job(connection, tenant, opening)
            if row["opening_status"] == "archived":
                raise AppError("DOCUMENT_ARCHIVED", "This job description has been archived.", 409)
            if row["id"] != revision:
                raise AppError("STALE_JD", "Reload the latest JD revision.", 409)
            next_revision = uuid4()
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
                    Jsonb({**row["extracted_data"], "facts": facts.model_dump(mode="json")}),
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
        """UPDATE frontdesk.job_openings SET title=%s,status='open',
           opened_at=coalesce(opened_at,now()),updated_at=now()
           WHERE tenant_id=%s AND id=%s""",
        (facts.title, tenant, opening),
    )
    if row["source_asset_id"]:
        read_asset(connection, tenant, row["source_asset_id"])
        update_asset(connection, tenant, row["source_asset_id"], status="published")
    if first and first["first"]:
        enqueue(
            connection,
            tenant,
            "match_new_jd",
            f"match-jd:{revision}",
            {"action": "retrieve_jd", "revision": str(revision)},
        )
