from uuid import UUID, uuid5

from psycopg import sql
from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.modules.cv_matching.schemas.assessment import REVIEW_THRESHOLD

JD_SOURCE = sql.SQL("""
    SELECT w.*,j.id AS revision_id,j.opening_id,'jd' AS kind,
           coalesce(j.extracted_data->'facts'->>'title',o.title) AS title
    FROM recent_jobs w
    JOIN frontdesk.job_revisions j
      ON j.tenant_id=w.tenant_id AND j.id::text=w.payload->>'revision'
    JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
""")
CV_SOURCE = sql.SQL("""
    SELECT w.*,r.id AS revision_id,NULL::uuid AS opening_id,'cv' AS kind,c.full_name AS title
    FROM recent_jobs w
    JOIN frontdesk.resume_revisions r
      ON r.tenant_id=w.tenant_id AND r.id::text=w.payload->>'revision'
    JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
    JOIN frontdesk.assets a ON (a.tenant_id,a.id)=(r.tenant_id,r.source_asset_id)
    WHERE a.deleted_at IS NULL AND (a.retention_expires_at IS NULL OR a.retention_expires_at>now())
      AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
""")


def record_progress(
    connection: Connection,
    tenant: UUID,
    job: UUID,
    revision: UUID,
    attempt: int,
    stage: str,
    data: Row,
    *,
    cv: bool,
) -> None:
    connection.execute(
        """INSERT INTO frontdesk.audit_events
           (tenant_id,id,event_type,target_type,target_id,after_data)
           VALUES (%s,%s,%s,%s,%s,%s)
           ON CONFLICT (tenant_id,id) DO NOTHING""",
        (
            tenant,
            uuid5(job, f"{stage}:{attempt}"),
            f"phase2.{'cv' if cv else 'jd'}_matching.{stage}",
            "resume_revision" if cv else "job_revision",
            revision,
            Jsonb({"job": str(job), "attempt": attempt, **data}),
        ),
    )


def resume_selection(
    connection: Connection,
    tenant: UUID,
    job: UUID,
    revision: UUID,
    attempt: int,
    *,
    cv: bool,
) -> bool:
    # The lease may expire after pairs were committed and before the job was marked succeeded.
    for previous in range(attempt - 1, 0, -1):
        events = connection.execute(
            """SELECT event_type,after_data - 'job' - 'attempt' AS payload
               FROM frontdesk.audit_events WHERE tenant_id=%s AND id=ANY(%s)""",
            (tenant, [uuid5(job, f"started:{previous}"), uuid5(job, f"selected:{previous}")]),
        ).fetchall()
        progress = {event["event_type"].rsplit(".", 1)[-1]: event["payload"] for event in events}
        if "selected" in progress:
            for stage, payload in progress.items():
                record_progress(connection, tenant, job, revision, attempt, stage, payload, cv=cv)
            return True
    return False


def match_runs(
    connection: Connection, tenant: UUID, revision: UUID | None = None, *, cv: bool = False
) -> list[Row]:
    revision_key = str(revision) if revision is not None else None
    job_type, action = ("match_cv", "retrieve_cv") if cv else ("match_new_jd", "retrieve_jd")
    return connection.execute(
        sql.SQL("""WITH recent_jobs AS (
               SELECT w.id,w.tenant_id,w.status,w.attempt_count,w.created_at,w.completed_at,
                      w.last_error_code,w.payload
               FROM frontdesk.workflow_jobs w
               WHERE w.tenant_id=%s AND w.job_type=%s
                 AND w.payload->>'action'=%s AND w.dedupe_key LIKE 'phase2:%%'
                 AND (%s::text IS NULL OR w.payload->>'revision'=%s)
               ORDER BY w.created_at DESC,w.id DESC LIMIT 30
           ), jobs AS (
               {source}
           )
           SELECT jobs.id,jobs.revision_id,jobs.opening_id,jobs.kind,jobs.title,jobs.created_at,
             jobs.payload ? 'rematch' AS rematch,
             started.occurred_at AS started_at,
             greatest(jobs.completed_at,grades.last_scored_at) AS completed_at,
             jobs.last_error_code,jobs.attempt_count,
             (started.after_data->>'checked')::int AS checked,
             (selected.after_data->>'uncertain')::int AS uncertain,
             CASE WHEN selected.id IS NOT NULL THEN grades.finalists END AS finalists,
             CASE WHEN selected.id IS NOT NULL THEN grades.graded END AS graded,
             CASE WHEN selected.id IS NOT NULL THEN grades.matched END AS matched,
             CASE WHEN selected.id IS NOT NULL THEN grades.ready END AS ready,
             CASE WHEN selected.id IS NOT NULL THEN grades.failed END AS failed,
             CASE WHEN jobs.status='succeeded' AND grades.pending>0 THEN 'grading'
                  WHEN jobs.status='succeeded' THEN 'complete'
                  WHEN jobs.status='queued' AND jobs.attempt_count>0 THEN 'retrying'
                  WHEN jobs.status='leased' AND started.id IS NOT NULL THEN 'matching'
                  WHEN jobs.status='leased' THEN 'searching'
                  ELSE jobs.status END AS status
           FROM jobs
           LEFT JOIN frontdesk.audit_events started
             ON started.tenant_id=jobs.tenant_id AND started.target_id=jobs.revision_id
             AND started.event_type='phase2.' || jobs.kind || '_matching.started'
             AND started.after_data->>'job'=jobs.id::text
             AND started.after_data->>'attempt'=jobs.attempt_count::text
           LEFT JOIN frontdesk.audit_events selected
             ON selected.tenant_id=jobs.tenant_id AND selected.target_id=jobs.revision_id
             AND selected.event_type='phase2.' || jobs.kind || '_matching.selected'
             AND selected.after_data->>'job'=jobs.id::text
             AND selected.after_data->>'attempt'=jobs.attempt_count::text
           CROSS JOIN LATERAL (
               SELECT count(*) AS finalists,
                   max(m.scored_at) AS last_scored_at,
                   count(*) FILTER (WHERE m.status='scored') AS graded,
                   count(*) FILTER (WHERE m.status='failed'
                       AND m.reason IS DISTINCT FROM 'Archived before grading.') AS failed,
                   count(*) FILTER (WHERE m.status='queued') AS pending,
                   count(*) FILTER (WHERE m.status='scored' AND m.score>%s) AS matched,
                   count(*) FILTER (WHERE m.status='scored' AND m.score>%s
                       AND j.is_searchable AND o.status='open'
                       AND (o.deadline_at IS NULL OR o.deadline_at>now()) AND r.is_searchable
                       AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
                       AND NOT EXISTS (
                           SELECT 1 FROM frontdesk.audit_events a
                           WHERE a.tenant_id=m.tenant_id AND a.event_type='phase2.match.decided'
                             AND a.after_data->>'cv'=m.resume_revision_id::text
                             AND a.after_data->>'jd'=m.job_revision_id::text
                       )) AS ready
               FROM jsonb_array_elements_text(coalesce(selected.after_data->'targets','[]'))
                    target(id)
               JOIN frontdesk.cv_matches m
                 ON m.tenant_id=jobs.tenant_id
                 AND m.job_revision_id=CASE WHEN jobs.kind='jd' THEN jobs.revision_id
                                            ELSE target.id::uuid END
                 AND m.resume_revision_id=CASE WHEN jobs.kind='cv' THEN jobs.revision_id
                                               ELSE target.id::uuid END
               JOIN frontdesk.resume_revisions r
                 ON (r.tenant_id,r.id)=(m.tenant_id,m.resume_revision_id)
               JOIN frontdesk.candidates c
                 ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
               JOIN frontdesk.job_revisions j
                 ON (j.tenant_id,j.id)=(m.tenant_id,m.job_revision_id)
               JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
           ) grades
           ORDER BY jobs.created_at DESC,jobs.id DESC""").format(
            source=CV_SOURCE if cv else JD_SOURCE
        ),
        (tenant, job_type, action, revision_key, revision_key, REVIEW_THRESHOLD, REVIEW_THRESHOLD),
    ).fetchall()
