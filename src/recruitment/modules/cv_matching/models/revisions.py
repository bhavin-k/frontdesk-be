from uuid import UUID

from recruitment.common.models.database import Connection, Row
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.cv_matching.adapters.embeddings import EMBEDDING_VERSION
from recruitment.modules.cv_matching.schemas.assessment import ROLE_CANDIDATES

JOB_CATALOG = """
    SELECT j.*, o.title FROM frontdesk.job_revisions j
    JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
    WHERE j.tenant_id=%s AND j.is_searchable AND o.status='open'
      AND j.extracted_data ? 'facts'
      AND (o.deadline_at IS NULL OR o.deadline_at > now())
"""
CV_CATALOG = """
    SELECT r.*, c.full_name AS title FROM frontdesk.resume_revisions r
    JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
    WHERE r.tenant_id=%s AND r.is_searchable AND r.extraction_status='ready'
      AND r.extracted_data ? 'facts'
      AND (c.retention_expires_at IS NULL OR c.retention_expires_at > now())
"""


def revision_row(connection: Connection, tenant: UUID, revision: UUID, *, cv: bool) -> Row:
    query = (
        "SELECT * FROM frontdesk.resume_revisions WHERE tenant_id=%s AND id=%s"
        if cv
        else "SELECT * FROM frontdesk.job_revisions WHERE tenant_id=%s AND id=%s"
    )
    row = connection.execute(query, (tenant, revision)).fetchone()
    if row is None:
        raise missing()
    return row


def retrieve(
    connection: Connection, tenant: UUID, keywords: str, vector: str, *, jobs: bool
) -> list[Row]:
    catalog = JOB_CATALOG if jobs else CV_CATALOG
    query = f"""
        WITH catalog AS NOT MATERIALIZED ({catalog}),
        lexical AS (
            SELECT id,row_number() OVER (ORDER BY rank DESC,id) AS position
            FROM (
                SELECT id,ts_rank_cd(search_vector,websearch_to_tsquery('english',%s)) AS rank
                FROM catalog WHERE search_vector @@ websearch_to_tsquery('english',%s)
            ) ranked ORDER BY position LIMIT %s
        ), semantic_candidates AS (
            SELECT id,embedding <=> %s::vector AS distance
            FROM catalog WHERE embedding IS NOT NULL AND embedding_model=%s
            ORDER BY embedding <=> %s::vector LIMIT %s
        ), semantic AS (
            SELECT id,row_number() OVER (ORDER BY distance,id) AS position
            FROM semantic_candidates
        ), ranks AS (
            SELECT id,1.0/(60+position) AS weight FROM lexical
            UNION ALL SELECT id,1.0/(60+position) FROM semantic
        )
        SELECT catalog.*,rankings.score AS retrieval_score FROM catalog JOIN (
            SELECT id,sum(weight) AS score FROM ranks GROUP BY id
        ) rankings USING (id)
        ORDER BY rankings.score DESC,catalog.id LIMIT %s
    """
    return connection.execute(
        query,
        (
            tenant,
            keywords,
            keywords,
            ROLE_CANDIDATES,
            vector,
            EMBEDDING_VERSION,
            vector,
            ROLE_CANDIDATES,
            ROLE_CANDIDATES,
        ),
    ).fetchall()


def mark_grading_complete(connection: Connection, tenant: UUID, cv: UUID) -> None:
    row = connection.execute(
        """SELECT r.source_asset_id,
              EXISTS (SELECT 1 FROM frontdesk.cv_matches m WHERE m.tenant_id=r.tenant_id
                AND m.resume_revision_id=r.id AND m.status='queued') AS pending,
              EXISTS (SELECT 1 FROM frontdesk.cv_matches m WHERE m.tenant_id=r.tenant_id
                AND m.resume_revision_id=r.id AND m.status='failed'
                AND m.reason IS DISTINCT FROM 'Archived before grading.') AS partial_failure
           FROM frontdesk.resume_revisions r
           WHERE r.tenant_id=%s AND r.id=%s""",
        (tenant, cv),
    ).fetchone()
    if row and row["source_asset_id"] and not row["pending"]:
        connection.execute(
            """UPDATE frontdesk.assets SET metadata=metadata || jsonb_build_object(
               'status','ready','code', CASE WHEN %s THEN 'PARTIAL_GRADING_FAILURE'
                                             ELSE metadata->>'code' END)
               WHERE tenant_id=%s AND id=%s AND metadata->>'status'='matching'""",
            (row["partial_failure"], tenant, row["source_asset_id"]),
        )
