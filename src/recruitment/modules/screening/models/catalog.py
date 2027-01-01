from uuid import UUID

from psycopg import sql

from recruitment.common.models.database import Connection, Row
from recruitment.common.models.pagination import page_order, page_result
from recruitment.modules.screening.models.call_results import FINISHED_CALLS, finished_calls
from recruitment.modules.screening.schemas.catalog import ScreeningCatalogQuery

SCREENED = sql.SQL("""
    SELECT s.id,s.application_id,s.candidate_id,s.opening_id,o.title,
           coalesce(c.full_name,'Candidate details needed') AS name,
           s.status,s.grading_status,s.overall_score,s.technical_score,s.general_score,
           s.scored_count,s.question_count,attempts.total AS attempt_count,
           attempts.duration_seconds,
           coalesce(attempts.last_call,s.finalized_at,s.updated_at) AS date,
           CASE WHEN s.status='completed' AND s.grading_status='ready' THEN 'completed'
                WHEN s.status='in_progress' OR s.grading_status='pending' AND s.status='completed'
                     THEN 'in_progress' ELSE 'attention' END AS review_status
    FROM frontdesk.screenings s
    JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
    JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(s.tenant_id,s.opening_id)
    JOIN LATERAL (
        SELECT count(*) AS total,
               max(coalesce(a.ended_at,a.answered_at,a.dialed_at,a.created_at)) AS last_call,
               coalesce(sum(extract(epoch FROM (a.ended_at-a.answered_at))),0) AS duration_seconds
        FROM frontdesk.call_attempts a WHERE a.tenant_id=s.tenant_id AND a.screening_id=s.id
          AND a.status IN ('active','ended','failed','cancelled')
    ) attempts ON true
    WHERE s.tenant_id=%s AND (attempts.total>0 OR s.status='completed')
      AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
""")


def screening_catalog(connection: Connection, tenant: UUID, filters: ScreeningCatalogQuery) -> Row:
    openings = connection.execute(
        sql.SQL("""SELECT opening_id AS id,title,count(*) AS total,
                          count(*) FILTER (WHERE review_status='completed') AS completed,
                          count(*) FILTER (WHERE review_status='attention') AS attention
                   FROM ({}) screened GROUP BY opening_id,title
                   ORDER BY lower(title),opening_id""").format(SCREENED),
        (tenant,),
    ).fetchall()
    results = page_result(
        connection,
        sql.SQL("""SELECT * FROM ({}) screened
                   WHERE (%s::uuid IS NULL OR opening_id=%s)
                     AND (%s::text IS NULL OR review_status=%s)
                     AND strpos(lower(concat_ws(' ',name,title)),lower(%s))>0
                     AND (%s::text IS NULL OR id IN (
                         SELECT screening_id FROM ({}) finished WHERE result=%s))""").format(
            SCREENED, FINISHED_CALLS
        ),
        (
            tenant,
            filters.opening,
            filters.opening,
            filters.status,
            filters.status,
            filters.q.strip(),
            filters.result,
            *finished_calls(tenant, filters),
            filters.result,
        ),
        page_order("overall_score" if filters.sort == "score" else filters.sort, filters.direction),
        filters.limit,
        filters.offset,
    )
    return {**results, "openings": openings}
