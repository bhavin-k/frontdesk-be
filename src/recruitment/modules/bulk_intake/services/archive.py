from uuid import UUID, uuid4, uuid5

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.archive import (
    DocumentKind,
    archive_document,
    delete_links,
    document,
    redact_document,
    require_deletable,
)
from recruitment.modules.bulk_intake.models.records import JOB_PREFIX, enqueue, missing
from recruitment.modules.bulk_intake.schemas.archive import DeleteConfirmation
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member


def archive(
    connection: Connection, identity: ActorIdentity, kind: DocumentKind, document_id: UUID
) -> Row:
    tenant = identity.tenant_id
    actor = ensure_member(connection, identity)
    item = document(connection, tenant, kind, document_id)
    if item.status == "deleted":
        raise missing()
    if item.status != "archived":
        archive_document(connection, tenant, item)
        append(
            connection,
            AuditEvent(
                uuid4(),
                tenant,
                actor,
                "phase2.document.archived",
                kind,
                document_id,
                {},
            ),
        )
    return {"status": "archived"}


def restore(
    connection: Connection, identity: ActorIdentity, kind: DocumentKind, document_id: UUID
) -> Row:
    tenant = identity.tenant_id
    actor = ensure_member(connection, identity)
    item = document(connection, tenant, kind, document_id)
    if item.status == "deleted":
        raise missing()
    if item.status != "archived":
        raise AppError("NOT_ARCHIVED", "This document is already outside Archive.", 409)
    if connection.execute(
        """SELECT 1 FROM frontdesk.workflow_jobs WHERE tenant_id=%s AND dedupe_key=%s
           AND status IN ('queued','leased')""",
        (tenant, JOB_PREFIX + f"purge-{kind}:{document_id}"),
    ).fetchone():
        raise AppError("DELETING", "Permanent deletion is already in progress.", 409)
    if kind == "cv":
        connection.execute(
            """UPDATE frontdesk.resume_revisions r SET is_searchable=true
               FROM frontdesk.assets a WHERE r.tenant_id=%s AND r.source_asset_id=%s
               AND (a.tenant_id,a.id)=(r.tenant_id,r.source_asset_id)
               AND r.id=(a.metadata->>'revision_id')::uuid AND r.extraction_status='ready'
               AND r.embedding IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM frontdesk.resume_revisions newer
                   WHERE newer.tenant_id=r.tenant_id AND newer.candidate_id=r.candidate_id
                   AND newer.is_searchable)""",
            (tenant, document_id),
        )
    elif item.revisions:
        connection.execute(
            """WITH latest AS (
               SELECT j.opening_id,j.published_at,a.metadata->>'opening_before_archive' AS prior
               FROM frontdesk.job_revisions j LEFT JOIN frontdesk.assets a
               ON (a.tenant_id,a.id)=(j.tenant_id,j.source_asset_id)
               WHERE j.tenant_id=%s AND j.opening_id=%s ORDER BY j.revision DESC LIMIT 1)
               UPDATE frontdesk.job_openings o SET updated_at=now(),status=CASE
               WHEN latest.prior IN ('open','closed','draft') THEN latest.prior
               WHEN latest.published_at IS NULL THEN 'draft' ELSE 'open' END
               FROM latest WHERE o.tenant_id=%s AND o.id=latest.opening_id""",
            (tenant, document_id, tenant),
        )
        connection.execute(
            """UPDATE frontdesk.job_revisions SET is_searchable=true WHERE tenant_id=%s AND id=(
               SELECT j.id FROM frontdesk.job_revisions j JOIN frontdesk.job_openings o
               ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
               WHERE j.tenant_id=%s AND j.opening_id=%s AND j.published_at IS NOT NULL
               AND o.status='open' ORDER BY j.revision DESC LIMIT 1)""",
            (tenant, tenant, document_id),
        )
    connection.execute(
        """UPDATE frontdesk.assets SET metadata=
           (metadata-'before_archive'-'opening_before_archive'-'retry_before_archive')
           || jsonb_build_object('retryable',
               coalesce(metadata->'retry_before_archive','false'::jsonb),
             'status',CASE
             WHEN metadata->>'before_archive' IN
               ('ready','failed','published','draft','identity_review')
             THEN metadata->>'before_archive'
             WHEN kind='cv' AND metadata ? 'revision_id' THEN 'ready'
             WHEN kind='jd' AND EXISTS (SELECT 1 FROM frontdesk.job_revisions j
                WHERE j.tenant_id=assets.tenant_id AND j.source_asset_id=assets.id
                AND j.published_at IS NOT NULL) THEN 'published'
             ELSE 'failed' END)
           WHERE tenant_id=%s AND id=ANY(%s) AND deleted_at IS NULL
           AND metadata->>'status'='archived'""",
        (tenant, item.files),
    )
    append(
        connection,
        AuditEvent(uuid4(), tenant, actor, "phase2.document.restored", kind, document_id, {}),
    )
    return {"status": "restored"}


def request_deletion(
    connection: Connection,
    identity: ActorIdentity,
    kind: DocumentKind,
    document_id: UUID,
    confirmation: DeleteConfirmation,
) -> Row:
    if identity.role != "admin":
        raise AppError("FORBIDDEN", "A workspace admin can permanently delete documents.", 403)
    tenant = identity.tenant_id
    actor = ensure_member(connection, identity)
    item = document(connection, tenant, kind, document_id)
    if item.status == "deleted":
        return {"status": "deleted"}
    require_deletable(connection, tenant, item, confirmation.matches, confirmation.applications)
    counts = {"matches": confirmation.matches, "applications": confirmation.applications}
    key = f"purge-{kind}:{document_id}"
    enqueue(
        connection,
        tenant,
        "match_cv" if kind == "cv" else "index_jd",
        key,
        {"action": "purge_document", "kind": kind, "document": str(document_id), **counts},
    )
    connection.execute(
        """UPDATE frontdesk.workflow_jobs SET status='queued',attempt_count=0,
                  run_at=now(),updated_at=now(),completed_at=NULL,last_error_code=NULL,
                  payload=payload || %s
           WHERE tenant_id=%s AND dedupe_key=%s AND status='failed'""",
        (Jsonb(counts), tenant, JOB_PREFIX + key),
    )
    append(
        connection,
        AuditEvent(
            uuid5(document_id, f"phase2.purge.{kind}"),
            tenant,
            actor,
            "phase2.document.deletion_requested",
            kind,
            document_id,
            counts,
        ),
    )
    return {"status": "queued"}


def purge_document(
    connection: Connection,
    tenant: UUID,
    kind: DocumentKind,
    document_id: UUID,
    matches: int,
    applications: int,
) -> list[UUID]:
    item = document(connection, tenant, kind, document_id)
    if item.status == "deleted":
        return item.files
    require_deletable(connection, tenant, item, matches, applications)
    delete_links(connection, tenant, item, matches, applications)
    redact_document(connection, tenant, item)
    return item.files
