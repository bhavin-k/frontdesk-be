from uuid import UUID, uuid5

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
                uuid5(document_id, f"phase2.archive.{kind}"),
                tenant,
                actor,
                "phase2.document.archived",
                kind,
                document_id,
                {},
            ),
        )
    return {"status": "archived"}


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
