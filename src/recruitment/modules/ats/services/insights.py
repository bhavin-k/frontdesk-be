from datetime import UTC, datetime, timedelta
from uuid import UUID

from psycopg import sql

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase
from recruitment.common.services.observability import annotate, observe
from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.modules.ats.models.pipeline import PIPELINE
from recruitment.modules.ats.schemas.insights import HiringBriefing
from recruitment.modules.bulk_intake.models.catalog import CV_CATALOG
from recruitment.modules.bulk_intake.models.summary import intake_metrics
from recruitment.modules.cv_matching.schemas.assessment import REVIEW_THRESHOLD
from recruitment.modules.screening.models.call_results import FINISHED_CALLS, finished_calls
from recruitment.modules.screening.schemas.catalog import CallInsightsQuery

TREND_DAYS = 14
OPENING_LIMIT = 6
UNANSWERED = ("no_answer", "voicemail", "failed")


def snapshot(database: SharedDatabase, tenant: UUID) -> Row:
    now = datetime.now(UTC)
    first_day = now.date() - timedelta(days=TREND_DAYS - 1)
    with database.transaction() as connection:
        metrics = intake_metrics(connection, tenant)
        pipeline_rows = connection.execute(
            sql.SQL("""SELECT opening_id,step,count(*) AS total FROM ({}) applications
                       GROUP BY opening_id,step""").format(sql.SQL(PIPELINE)),
            (tenant, tenant, REVIEW_THRESHOLD, tenant),
        ).fetchall()
        all_openings = connection.execute(
            """SELECT id,title FROM frontdesk.job_openings
               WHERE tenant_id=%s AND status='open'""",
            (tenant,),
        ).fetchall()
        source_rows = connection.execute(
            sql.SQL("""SELECT source,CASE WHEN date_added >= %s THEN
                       (date_added AT TIME ZONE 'UTC')::date END AS day,count(*) AS total
                       FROM ({}) cvs GROUP BY source,day""").format(CV_CATALOG),
            (first_day, tenant, None, None, None, ""),
        ).fetchall()
    counts: dict[str, int] = {}
    by_opening: dict[UUID, dict[str, int]] = {}
    for row in pipeline_rows:
        step, total = row["step"], row["total"]
        counts[step] = counts.get(step, 0) + total
        by_opening.setdefault(row["opening_id"], {})[step] = total
    openings = []
    for opening in all_openings:
        stages = by_opening.get(opening["id"], {})
        openings.append(
            {
                **opening,
                "total": sum(stages.values()),
                "review": stages.get("review", 0) + stages.get("screening_review", 0),
            }
        )
    openings.sort(key=lambda item: (-item["review"], -item["total"], item["title"].casefold()))
    sources = {"email": 0, "upload": 0}
    trend = {(first_day + timedelta(days=i)).isoformat(): 0 for i in range(TREND_DAYS)}
    for row in source_rows:
        sources[row["source"]] += row["total"]
        if row["day"] and row["day"].isoformat() in trend:
            trend[row["day"].isoformat()] += row["total"]
    return {
        **metrics,
        "open_openings": len(all_openings),
        "stage_counts": counts,
        "openings": openings[:OPENING_LIMIT],
        "sources": sources,
        "trend": [{"date": day, "total": total} for day, total in trend.items()],
        "as_of": now.isoformat(),
    }


def call_results(database: SharedDatabase, tenant: UUID, filters: CallInsightsQuery) -> Row:
    """Count how screening calls ended, with the jobs that have calls in the period."""
    with database.transaction() as connection:
        rows = connection.execute(
            sql.SQL("""SELECT opening_id,title,result,count(*) AS total,
                              coalesce(sum(seconds),0)::float AS seconds
                       FROM ({}) finished GROUP BY opening_id,title,result
                       ORDER BY lower(title),opening_id""").format(FINISHED_CALLS),
            finished_calls(tenant, filters),
        ).fetchall()
    counts: dict[str, int] = {}
    seconds = 0.0
    for row in rows:
        if filters.opening in (None, row["opening_id"]):
            counts[row["result"]] = counts.get(row["result"], 0) + row["total"]
            if row["result"] not in UNANSWERED:
                seconds += row["seconds"]
    total = sum(counts.values())
    answered = total - sum(counts.get(result, 0) for result in UNANSWERED)
    return {
        "total": total,
        "answered": answered,
        "average_seconds": round(seconds / answered) if answered else None,
        "results": counts,
        "openings": [
            {"id": opening, "title": title}
            for opening, title in dict.fromkeys((row["opening_id"], row["title"]) for row in rows)
        ],
    }


def briefing(sarvam: SarvamDocuments, metrics: Row) -> HiringBriefing:
    # Only aggregates reach the model; applicant and opening text stay in Frontdesk.
    data = {
        key: metrics[key]
        for key in (
            "total_cvs",
            "total_jds",
            "cvs_above_threshold",
            "open_openings",
            "stage_counts",
            "score_bands",
            "sources",
            "trend",
        )
    }
    with observe("ats.hiring_briefing", input_fields=data) as observation:
        result = sarvam.generate(
            HiringBriefing,
            "You are a recruiting operations assistant. Explain the supplied current hiring "
            "counts in plain language. Highlight the actual biggest workload or bottleneck, "
            "then suggest one to three actions that HR can take now. Use only supplied counts; "
            "never invent trends, conversion rates, candidate details or hiring decisions. "
            "CV counts are documents, stage counts are application pairs; do not compare them "
            "as a funnel conversion. Each action must name the task for its destination: "
            "review = inspect pending match evidence; shortlisted = check pending invitations; "
            "waiting = check booking or candidate information; scheduled = check upcoming calls; "
            "screening_review = review completed calls; interview = review interview scheduling; "
            "intake or openings = inspect CV intake or open roles. Do not tell HR to accept, "
            "reject, promote, move, or qualify any applicant. Do not suggest skipping stages. "
            "Give process tasks that leave individual decisions to HR. When a stage is empty, "
            "do not recommend reviewing it. Be brief and specific.",
            [data_part(data)],
            max_tokens=1200,
        )
        annotate(observation, output=result.model_dump(mode="json"))
    return result
