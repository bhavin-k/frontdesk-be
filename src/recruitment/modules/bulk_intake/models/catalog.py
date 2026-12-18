from uuid import UUID

from psycopg import sql

from recruitment.common.models.database import Connection, Row
from recruitment.common.models.pagination import page_order, page_result
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.bulk_intake.schemas.catalog import CVCatalogQuery
from recruitment.modules.candidates.models.profiles import normalize_phone
from recruitment.modules.cv_matching.models.match_runs import match_runs
from recruitment.modules.cv_matching.schemas.assessment import documented_experience

ACCEPTED_OPENINGS = sql.SQL("""
    SELECT jsonb_agg(
        jsonb_build_object('title',coalesce(j.extracted_data->'facts'->>'title',o.title),
                           'opening_id',o.id,'job_revision_id',j.id)
        ORDER BY event.occurred_at DESC,event.id
    ) AS openings
    FROM frontdesk.audit_events event
    JOIN frontdesk.job_revisions j
      ON j.tenant_id=event.tenant_id AND j.id::text=event.after_data->>'jd'
    JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
    WHERE event.tenant_id=r.tenant_id AND event.event_type='phase2.match.decided'
      AND event.after_data->>'decision'='accept' AND event.after_data->>'cv'=r.id::text
      AND EXISTS (SELECT FROM frontdesk.cv_matches m WHERE m.tenant_id=r.tenant_id
                  AND m.resume_revision_id=r.id AND m.job_revision_id=j.id)
""")

CV_CATALOG = sql.SQL("""
    SELECT a.id,a.metadata->>'phase2_batch' AS batch_id,
           a.original_filename AS filename,a.created_at AS date_added,
           coalesce(c.full_name,nullif(a.metadata->'facts'->>'name',''),
                    a.original_filename) AS name,
           a.metadata->>'status' AS status,a.metadata->>'code' AS code,
           a.metadata->'facts'->>'title' AS title,r.id AS revision_id,
           coalesce(r.is_searchable,false) AS indexed,
           CASE WHEN a.metadata ? 'facts' THEN array_remove(ARRAY[
             CASE WHEN c.full_name IS NULL THEN 'Name' END,
             CASE WHEN c.email IS NULL THEN 'Email' END,
             CASE WHEN nullif(btrim(a.metadata->'facts'->>'phone'),'') IS NULL THEN 'Phone' END,
             CASE WHEN r.extracted_data->'hr_details'->>'total_months' IS NULL AND (
               coalesce(jsonb_array_length(a.metadata->'facts'->'employment'),0)=0
               OR EXISTS (SELECT 1 FROM jsonb_array_elements(
                   coalesce(a.metadata->'facts'->'employment','[]')) e
                   WHERE e->>'start_month' IS NULL OR (e->>'end_month' IS NULL
                         AND coalesce((e->>'current')::boolean,false)=false))
             ) THEN 'Experience' END
           ],NULL) ELSE ARRAY[]::text[] END AS missing_details,
           de.status AS deletion_status,
           coalesce(accepted.openings,'[]') AS accepted
    FROM frontdesk.assets a
    LEFT JOIN frontdesk.resume_revisions r ON (r.tenant_id,r.id)=(a.tenant_id,
        (a.metadata->>'revision_id')::uuid)
    LEFT JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
    LEFT JOIN frontdesk.workflow_jobs de ON de.tenant_id=a.tenant_id
      AND de.dedupe_key='phase2:purge-cv:' || a.id::text
    LEFT JOIN LATERAL ({accepted}) accepted ON true
    WHERE a.tenant_id=%s AND a.kind='cv' AND a.metadata ? 'phase2_batch'
      AND a.deleted_at IS NULL AND (a.retention_expires_at IS NULL OR a.retention_expires_at>now())
      AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
      AND (%s::text IS NULL OR a.metadata->>'status'=%s)
      AND (%s::text='archived' OR a.metadata->>'status' IS DISTINCT FROM 'archived')
      AND strpos(lower(concat_ws(' ',c.full_name,a.original_filename,
            a.metadata->'facts'->>'name',a.metadata->'facts'->>'title',
            a.metadata->'facts'->>'roles',a.metadata->'facts'->>'skills')),lower(%s))>0
""").format(accepted=ACCEPTED_OPENINGS)


def list_cvs(connection: Connection, tenant: UUID, filters: CVCatalogQuery) -> Row:
    return page_result(
        connection,
        sql.SQL("SELECT * FROM ({}) cv WHERE NOT %s OR cardinality(missing_details)>0").format(
            CV_CATALOG
        ),
        (
            tenant,
            filters.status,
            filters.status,
            filters.status,
            filters.q.strip(),
            filters.needs_details,
        ),
        page_order("name" if filters.sort == "name" else "date_added", filters.direction),
        filters.limit,
        filters.offset,
    )


def cv_revision(connection: Connection, tenant: UUID, revision: UUID) -> Row:
    row = connection.execute(
        sql.SQL("""SELECT r.id AS revision_id,r.candidate_id,a.id,a.original_filename AS name,
                  a.metadata->>'phase2_batch' AS batch_id,a.metadata->>'status' AS status,
                  r.extracted_data->'facts' || jsonb_build_object(
                      'name',c.full_name,'email',c.email) AS facts,r.is_searchable AS indexed,
                    r.extracted_data->>'candidate_notes' AS candidate_notes,
                    r.extracted_data->'hr_details' AS hr_details,
                    r.extracted_data->'candidate_note_answers' AS candidate_note_answers,
                  c.email IS NULL AS contact_needed,
                  coalesce(accepted.openings,'[]') AS accepted,
                  coalesce(jsonb_array_length(r.extracted_data->'pages'),0) AS page_count
           FROM frontdesk.resume_revisions r
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
           LEFT JOIN frontdesk.assets a ON (a.tenant_id,a.id)=(r.tenant_id,r.source_asset_id)
             AND a.deleted_at IS NULL
             AND (a.retention_expires_at IS NULL OR a.retention_expires_at>now())
           LEFT JOIN LATERAL ({accepted}) accepted ON true
           WHERE r.tenant_id=%s AND r.id=%s AND r.extracted_data ? 'facts'
             AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())""").format(
            accepted=ACCEPTED_OPENINGS
        ),
        (tenant, revision),
    ).fetchone()
    if row is None:
        raise missing()
    row["kind"] = "cv"
    row["phone_e164"] = normalize_phone((row["facts"] or {}).get("phone") or "") or None
    row["experience"] = documented_experience(row["facts"])
    runs = match_runs(connection, tenant, revision, cv=True)
    row["match_run"] = runs[0] if runs else None
    return row
