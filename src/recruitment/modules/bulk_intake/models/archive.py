from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from recruitment.common.models.database import Connection, Row
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.cv_matching.models.revisions import mark_grading_complete

type DocumentKind = Literal["cv", "jd"]


@dataclass(frozen=True, slots=True)
class ArchiveDocument:
    id: UUID
    kind: DocumentKind
    status: str
    revisions: list[UUID]
    files: list[UUID]


def document(
    connection: Connection, tenant: UUID, kind: DocumentKind, document_id: UUID
) -> ArchiveDocument:
    if kind == "cv":
        asset = connection.execute(
            """SELECT deleted_at,metadata->>'status' AS status FROM frontdesk.assets
               WHERE tenant_id=%s AND id=%s AND kind='cv' AND metadata ? 'phase2_batch'""",
            (tenant, document_id),
        ).fetchone()
        if asset is None:
            raise missing()
        rows = connection.execute(
            "SELECT id FROM frontdesk.resume_revisions WHERE tenant_id=%s AND source_asset_id=%s",
            (tenant, document_id),
        ).fetchall()
        return ArchiveDocument(
            document_id,
            kind,
            "deleted" if asset["deleted_at"] else asset["status"],
            [row["id"] for row in rows],
            [document_id],
        )
    rows = connection.execute(
        """SELECT j.id,j.source_asset_id,j.extracted_data ? 'facts' AS imported,o.status
           FROM frontdesk.job_openings o JOIN frontdesk.job_revisions j
             ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
           WHERE o.tenant_id=%s AND o.id=%s ORDER BY j.revision DESC""",
        (tenant, document_id),
    ).fetchall()
    if not rows:
        upload = connection.execute(
            """SELECT a.deleted_at, a.metadata->>'status' AS status FROM frontdesk.assets a
               WHERE a.tenant_id=%s AND a.id=%s AND a.kind='jd' AND a.metadata ? 'phase2_batch'
                 AND NOT EXISTS (SELECT 1 FROM frontdesk.job_revisions j
                                 WHERE (j.tenant_id,j.source_asset_id)=(a.tenant_id,a.id))""",
            (tenant, document_id),
        ).fetchone()
        if upload is None:
            raise missing()
        return ArchiveDocument(
            document_id,
            kind,
            "deleted" if upload["deleted_at"] else upload["status"],
            [],
            [document_id],
        )
    if not any(row["imported"] for row in rows) and rows[0]["status"] != "archived":
        raise missing()
    files = sorted({row["source_asset_id"] for row in rows if row["source_asset_id"]})
    status = rows[0]["status"] if any(row["imported"] for row in rows) else "deleted"
    return ArchiveDocument(document_id, kind, status, [row["id"] for row in rows], files)


def impact(connection: Connection, tenant: UUID, item: ArchiveDocument) -> Row:
    cv, jd = (item.revisions, []) if item.kind == "cv" else ([], item.revisions)
    row = connection.execute(
        """WITH related_applications AS (
                SELECT tenant_id,id,stage FROM frontdesk.applications
                WHERE tenant_id=%s AND (resume_revision_id=ANY(%s) OR job_revision_id=ANY(%s))
           )
           SELECT
            (SELECT count(*) FROM frontdesk.cv_matches
             WHERE tenant_id=%s AND (resume_revision_id=ANY(%s) OR job_revision_id=ANY(%s))
            ) AS matches,
            (SELECT count(*) FROM related_applications) AS applications,
            (SELECT count(*) FROM related_applications WHERE stage='screening') AS in_screening,
            EXISTS (SELECT 1 FROM frontdesk.screenings s
                    WHERE s.tenant_id=%s
                      AND (s.resume_revision_id=ANY(%s) OR s.job_revision_id=ANY(%s)
                           OR s.application_id IN (SELECT a.id FROM related_applications a))
            ) AS has_screenings,
            EXISTS (SELECT 1 FROM frontdesk.assets a WHERE a.tenant_id=%s AND a.id=ANY(%s)
              AND (a.bucket<>'phase2' OR a.storage_backend<>'local'
                   OR NOT (a.metadata ? 'phase2_batch') OR a.source_message_id IS NOT NULL
                   OR a.kind<>%s
                   OR EXISTS (SELECT 1 FROM frontdesk.resume_revisions r
                              WHERE (r.tenant_id,r.source_asset_id)=(a.tenant_id,a.id)
                                AND NOT (r.id=ANY(%s)))
                   OR EXISTS (SELECT 1 FROM frontdesk.job_revisions j
                              WHERE (j.tenant_id,j.source_asset_id)=(a.tenant_id,a.id)
                                AND NOT (j.id=ANY(%s)))
              )) AS shared_file""",
        (
            tenant,
            cv,
            jd,
            tenant,
            cv,
            jd,
            tenant,
            cv,
            jd,
            tenant,
            item.files,
            item.kind,
            cv,
            jd,
        ),
    ).fetchone()
    if row is None:
        raise missing()
    return {
        **row,
        "archived": item.status == "archived",
        "can_delete": item.status == "archived"
        and not (row["has_screenings"] or row["in_screening"] or row["shared_file"]),
    }


def archive_document(connection: Connection, tenant: UUID, item: ArchiveDocument) -> None:
    cv, jd = (item.revisions, []) if item.kind == "cv" else ([], item.revisions)
    connection.execute(
        """UPDATE frontdesk.workflow_jobs SET status='cancelled',lease_token=NULL,
                  leased_until=NULL,completed_at=now(),updated_at=now()
           WHERE tenant_id=%s AND dedupe_key LIKE 'phase2:%%' AND status IN ('queued','leased')
             AND job_type IN ('index_jd','match_cv','match_new_jd')
             AND payload->>'action'<>'purge_document'
             AND (payload->>'file'=ANY(%s)
               OR (payload->>'action' IN ('index_cv','retrieve_cv','reindex_cv')
                   AND payload->>'revision'=ANY(%s))
               OR (payload->>'action' IN ('publish','retrieve_jd','reindex_jd')
                   AND payload->>'revision'=ANY(%s))
               OR (payload->>'action'='grade'
                   AND (payload->>'cv'=ANY(%s) OR payload->>'jd'=ANY(%s))))""",
        (
            tenant,
            list(map(str, item.files)),
            list(map(str, cv)),
            list(map(str, jd)),
            list(map(str, cv)),
            list(map(str, jd)),
        ),
    )
    if item.kind == "cv":
        connection.execute(
            """UPDATE frontdesk.resume_revisions SET is_searchable=false
               WHERE tenant_id=%s AND id=ANY(%s)""",
            (tenant, cv),
        )
    elif item.revisions:
        connection.execute(
            """UPDATE frontdesk.job_openings SET status='archived',updated_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (tenant, item.id),
        )
        connection.execute(
            """UPDATE frontdesk.job_revisions SET is_searchable=false
               WHERE tenant_id=%s AND id=ANY(%s)""",
            (tenant, jd),
        )
    connection.execute(
        """UPDATE frontdesk.assets SET metadata=metadata ||
                  jsonb_build_object('status','archived','retryable',false,
                    'retry_before_archive',metadata->'retryable',
                    'before_archive',metadata->'status','opening_before_archive',%s::text)
           WHERE tenant_id=%s AND id=ANY(%s) AND deleted_at IS NULL
             AND bucket='phase2' AND metadata ? 'phase2_batch'
             AND (%s OR (
               NOT EXISTS (SELECT 1 FROM frontdesk.job_revisions j
                           WHERE (j.tenant_id,j.source_asset_id)=(assets.tenant_id,assets.id)
                             AND NOT (j.id=ANY(%s)))
               AND NOT EXISTS (SELECT 1 FROM frontdesk.resume_revisions r
                               WHERE (r.tenant_id,r.source_asset_id)=(assets.tenant_id,assets.id)
                                 AND NOT (r.id=ANY(%s)))
             ))""",
        (item.status, tenant, item.files, item.kind == "cv", jd, cv),
    )
    stopped = connection.execute(
        """UPDATE frontdesk.cv_matches SET status='failed',reason='Archived before grading.'
           WHERE tenant_id=%s AND status='queued'
             AND (resume_revision_id=ANY(%s) OR job_revision_id=ANY(%s))
           RETURNING resume_revision_id""",
        (tenant, cv, jd),
    ).fetchall()
    for revision in {row["resume_revision_id"] for row in stopped}:
        mark_grading_complete(connection, tenant, revision)


def require_deletable(
    connection: Connection, tenant: UUID, item: ArchiveDocument, matches: int, applications: int
) -> None:
    if item.status != "archived":
        raise AppError("ARCHIVE_REQUIRED", "Move this document to Archive before deleting it.", 409)
    current = impact(connection, tenant, item)
    if current["has_screenings"] or current["in_screening"]:
        raise AppError(
            "DOCUMENT_HAS_SCREENINGS",
            "This document is linked to a screening and stays in Archive.",
            409,
        )
    if current["shared_file"]:
        raise AppError("SHARED_DOCUMENT", "Another document uses this file.", 409)
    if (current["matches"], current["applications"]) != (matches, applications):
        raise AppError(
            "DELETION_IMPACT_CHANGED",
            "The linked records changed. Reopen the dialog and review the updated counts.",
            409,
        )


def delete_links(
    connection: Connection, tenant: UUID, item: ArchiveDocument, matches: int, applications: int
) -> None:
    if matches or applications:
        connection.execute(
            "SELECT frontdesk.delete_archived_document_links(%s,%s,%s,%s,%s)",
            (tenant, item.kind, item.id, matches, applications),
        )


def redact_document(connection: Connection, tenant: UUID, item: ArchiveDocument) -> None:
    if item.kind == "cv":
        connection.execute(
            """UPDATE frontdesk.resume_revisions SET extracted_data='{}',search_text='',
                      is_searchable=false,embedding=NULL,embedding_model=NULL,embedding_paths='{}'
               WHERE tenant_id=%s AND id=ANY(%s)""",
            (tenant, item.revisions),
        )
    elif item.revisions:
        connection.execute(
            """UPDATE frontdesk.job_revisions SET extracted_data='{}',search_text='',
                      description_text='Deleted job description',is_searchable=false,
                      embedding=NULL,embedding_model=NULL,embedding_paths='{}'
               WHERE tenant_id=%s AND id=ANY(%s)""",
            (tenant, item.revisions),
        )
        connection.execute(
            """UPDATE frontdesk.job_openings SET title='Deleted job description',updated_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (tenant, item.id),
        )
    connection.execute(
        """UPDATE frontdesk.assets SET deleted_at=now(),original_filename=NULL,byte_length=0,
                  sha256=decode(repeat('00',32),'hex'),
                  metadata=jsonb_build_object('phase2_batch', metadata->>'phase2_batch',
                                              'status','deleted')
           WHERE tenant_id=%s AND id=ANY(%s) AND deleted_at IS NULL""",
        (tenant, item.files),
    )
