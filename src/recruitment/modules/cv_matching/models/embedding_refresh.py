from uuid import UUID

from recruitment.common.models.database import Connection, Row
from recruitment.modules.cv_matching.adapters.embeddings import EMBEDDING_VERSION
from recruitment.modules.cv_matching.models.revisions import CV_CATALOG, JOB_CATALOG

PREVIOUS_EMBEDDING_VERSION = "bge-m3:790764642607:zero-pad-1536-v1"


def queue_legacy_embeddings(connection: Connection) -> int:
    """Schedule refreshes for previously indexed Phase 2 revisions."""
    result = connection.execute(
        """WITH pending AS (
               SELECT tenant_id,id,'match_cv' AS job_type,'reindex_cv' AS action
               FROM frontdesk.resume_revisions
               WHERE is_searchable AND embedding_model=%s AND extracted_data ? 'facts'
               UNION ALL
               SELECT tenant_id,id,'index_jd','reindex_jd'
               FROM frontdesk.job_revisions
               WHERE is_searchable AND embedding_model=%s AND extracted_data ? 'facts'
           )
           INSERT INTO frontdesk.workflow_jobs AS existing (tenant_id,job_type,dedupe_key,payload)
           SELECT tenant_id,job_type,'phase2:' || action || ':' || id::text || ':' || %s,
                  jsonb_build_object('action',action,'revision',id::text)
           FROM pending
           ON CONFLICT (tenant_id,dedupe_key) DO UPDATE
             SET status='queued',attempt_count=0,run_at=now(),updated_at=now(),
                 completed_at=NULL,last_error_code=NULL
           WHERE existing.status='failed'""",
        (PREVIOUS_EMBEDDING_VERSION, PREVIOUS_EMBEDDING_VERSION, EMBEDDING_VERSION),
    )
    return result.rowcount


def legacy_embedding_source(
    connection: Connection, tenant: UUID, revision: UUID, *, cv: bool
) -> Row | None:
    catalog = CV_CATALOG if cv else JOB_CATALOG
    return connection.execute(
        f"""SELECT * FROM ({catalog}) AS eligible WHERE id=%s AND embedding_model=%s""",
        (tenant, revision, PREVIOUS_EMBEDDING_VERSION),
    ).fetchone()


def replace_legacy_embedding(
    connection: Connection, tenant: UUID, revision: UUID, vector: str, *, cv: bool
) -> None:
    query = (
        """UPDATE frontdesk.resume_revisions SET embedding=%s::vector,embedding_model=%s
           WHERE tenant_id=%s AND id=%s AND is_searchable AND embedding_model=%s"""
        if cv
        else """UPDATE frontdesk.job_revisions SET embedding=%s::vector,embedding_model=%s
                WHERE tenant_id=%s AND id=%s AND is_searchable AND embedding_model=%s"""
    )
    connection.execute(
        query, (vector, EMBEDDING_VERSION, tenant, revision, PREVIOUS_EMBEDDING_VERSION)
    )
