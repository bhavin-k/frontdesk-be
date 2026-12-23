from uuid import UUID

from psycopg import sql

from recruitment.common.models.database import Connection, Row
from recruitment.common.models.pagination import page_order, page_result
from recruitment.modules.ats.models.pipeline import PIPELINE
from recruitment.modules.cv_matching.schemas.assessment import REVIEW_THRESHOLD
from recruitment.modules.jd_indexing.schemas.catalog import JobCatalogQuery

FAMILY_RULES = (
    ("full_stack", "full[ -]?stack|mern|mean"),
    ("qa_testing", "qa|test(er|ing)?|quality assurance|sdet"),
    ("cloud_devops", "cloud|devops|dev ops|sre|site reliability|platform engineer"),
    ("frontend", "front[ -]?end|react|angular|next[.]?js|vue|ui developer"),
    ("backend", "back[ -]?end|node[.]?js|api developer|server[ -]?side"),
    ("data_ai", "data|machine learning|ml|ai|analytics"),
)


def family_case(column: str) -> sql.Composable:
    return sql.SQL("CASE {} END").format(
        sql.SQL(" ").join(
            sql.SQL("WHEN {} ~ {} THEN {}").format(
                sql.Identifier(column),
                sql.Literal(f"(^|[^a-z])({pattern})([^a-z]|$)"),
                sql.Literal(key),
            )
            for key, pattern in FAMILY_RULES
        )
    )


CATALOG = sql.SQL("""
    WITH source AS (
        SELECT o.id, j.id AS revision_id, j.source_asset_id AS file_id,
               a.metadata->>'phase2_batch' AS batch_id,
               coalesce(j.extracted_data->'facts'->>'title',o.title) AS name,
               lower(coalesce(j.extracted_data->'facts'->>'title',o.title)) AS name_key,
               lower(j.extracted_data->'facts'->>'roles') AS roles_key,
               o.created_at AS date_added, greatest(o.updated_at,j.created_at) AS updated_at,
               CASE WHEN o.status='open' THEN 'published' ELSE o.status END AS status,
               de.status AS deletion_status,
               j.published_at IS NULL AND o.status='open' AS has_draft,
               j.extracted_data->'facts'->'minimum_months' AS minimum_months,
               coalesce(j.extracted_data->'facts'->'skills','[]'::jsonb) AS skills,
               lower(concat_ws(' ',o.title,j.extracted_data->'facts'->>'title',
                       j.extracted_data->'facts'->>'roles',
                       j.extracted_data->'facts'->>'skills',
                       j.extracted_data->'facts'->>'required')) AS haystack
        FROM frontdesk.job_openings o
        JOIN LATERAL (
            SELECT r.id,r.source_asset_id,r.created_at,r.published_at,r.extracted_data
            FROM frontdesk.job_revisions r WHERE (r.tenant_id,r.opening_id)=(o.tenant_id,o.id)
            ORDER BY r.revision DESC LIMIT 1
        ) j ON true
        LEFT JOIN frontdesk.assets a ON (a.tenant_id,a.id)=(o.tenant_id,j.source_asset_id)
        LEFT JOIN frontdesk.workflow_jobs de ON de.tenant_id=o.tenant_id
          AND de.dedupe_key='phase2:purge-jd:' || o.id::text
        WHERE o.tenant_id=%s AND j.extracted_data ? 'facts'
        UNION ALL
        SELECT a.id,NULL::uuid,a.id,a.metadata->>'phase2_batch',a.original_filename,
               lower(a.original_filename),NULL::text,a.created_at,a.created_at,'archived',
               de.status,false,NULL::jsonb,'[]'::jsonb,lower(a.original_filename)
        FROM frontdesk.assets a
        LEFT JOIN frontdesk.workflow_jobs de ON de.tenant_id=a.tenant_id
          AND de.dedupe_key='phase2:purge-jd:' || a.id::text
        WHERE a.tenant_id=%s AND a.kind='jd' AND a.deleted_at IS NULL
          AND a.metadata ? 'phase2_batch' AND a.metadata->>'status'='archived'
          AND NOT EXISTS (SELECT 1 FROM frontdesk.job_revisions j
                          WHERE (j.tenant_id,j.source_asset_id)=(a.tenant_id,a.id))
    )
    SELECT id,revision_id,file_id,batch_id,name,date_added,updated_at,status,has_draft,
           deletion_status,minimum_months,skills,
           coalesce({title_family},{role_family},'other') AS category
    FROM source
    WHERE strpos(haystack,lower(%s))>0
       AND (%s::text IS NULL OR status=%s OR (%s::text='draft' AND has_draft))
       AND (%s::text='archived' OR status<>'archived')
""").format(title_family=family_case("name_key"), role_family=family_case("roles_key"))


def list_jobs(connection: Connection, tenant: UUID, filters: JobCatalogQuery) -> Row:
    parameters = (
        tenant,
        tenant,
        filters.q.strip(),
        filters.status,
        filters.status,
        filters.status,
        filters.status,
    )
    ordered = page_order(
        {"date": "date_added", "name": "name", "updated": "updated_at"}[filters.sort],
        filters.direction,
    )
    page = page_result(
        connection,
        sql.SQL("SELECT * FROM ({catalog}) AS jobs WHERE %s::text IS NULL OR category=%s").format(
            catalog=CATALOG
        ),
        (*parameters, filters.category, filters.category),
        ordered,
        filters.limit,
        filters.offset,
    )
    page["categories"] = connection.execute(
        sql.SQL(
            "SELECT category,count(*) AS total FROM ({catalog}) AS jobs GROUP BY category"
        ).format(catalog=CATALOG),
        parameters,
    ).fetchall()
    if filters.status != "archived":
        statuses = connection.execute(
            sql.SQL("""SELECT status,count(*) AS total FROM ({catalog}) AS jobs
                       WHERE %s::text IS NULL OR category=%s GROUP BY status""").format(
                catalog=CATALOG
            ),
            (
                tenant,
                tenant,
                filters.q.strip(),
                None,
                None,
                None,
                None,
                filters.category,
                filters.category,
            ),
        ).fetchall()
        page["statuses"] = {row["status"]: row["total"] for row in statuses}
    openings = [item["id"] for item in page["items"] if item["revision_id"]]
    if openings and filters.status != "archived":
        counts = connection.execute(
            sql.SQL("""SELECT opening_id,step,count(*) AS total
                       FROM ({}) AS applicants WHERE opening_id=ANY(%s)
                       GROUP BY opening_id,step""").format(sql.SQL(PIPELINE)),
            (tenant, tenant, REVIEW_THRESHOLD, tenant, openings),
        ).fetchall()
        by_opening: dict[UUID, dict[str, int]] = {opening: {} for opening in openings}
        for row in counts:
            by_opening[row["opening_id"]][row["step"]] = row["total"]
        for item in page["items"]:
            item["pipeline_counts"] = by_opening.get(item["id"], {})
    return page
