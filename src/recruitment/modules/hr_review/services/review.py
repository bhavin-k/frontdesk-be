from typing import Literal
from uuid import UUID, uuid5

from psycopg import sql

from recruitment.common.models.database import Connection, Row
from recruitment.common.models.pagination import page_result
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.cv_matching.schemas.assessment import REVIEW_THRESHOLD, enters_review
from recruitment.modules.cv_matching.services.matching import pair_is_current
from recruitment.modules.hr_review.schemas.decision import DecideMatch
from recruitment.modules.hr_review.services.evidence_review import evidence_review

MATCH_FIELDS = """
      m.resume_revision_id,m.job_revision_id,m.resume_revision_id AS id,
      m.status,m.score,m.reason,m.evidence,m.model_id,m.rubric_version,m.created_at,
      m.scored_at,r.candidate_id,j.opening_id,
      coalesce(j.extracted_data->'facts'->>'title',o.title) AS title,
      coalesce(nullif(r.extracted_data->'facts'->>'name',''),c.full_name) AS full_name,
      r.source_asset_id AS cv_file_id,j.source_asset_id AS jd_file_id,
      (r.is_searchable AND j.is_searchable AND o.status='open'
                AND (o.deadline_at IS NULL OR o.deadline_at>now())) AS active,
      decision.value AS decision,decision.value IS NOT NULL AS decided,
      decision.source AS decision_source
"""
MATCH_FROM = """
    FROM frontdesk.cv_matches m
    JOIN frontdesk.resume_revisions r ON (r.tenant_id,r.id)=(m.tenant_id,m.resume_revision_id)
    JOIN frontdesk.job_revisions j ON (j.tenant_id,j.id)=(m.tenant_id,m.job_revision_id)
    JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
    JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
    LEFT JOIN LATERAL (
        SELECT after_data->>'decision' AS value,after_data->>'source' AS source
        FROM frontdesk.audit_events a
        WHERE a.tenant_id=m.tenant_id AND a.event_type='phase2.match.decided'
          AND a.after_data->>'cv'=m.resume_revision_id::text
          AND a.after_data->>'jd'=m.job_revision_id::text LIMIT 1
    ) decision ON true
    WHERE m.tenant_id=%s AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
"""
MATCHES = f"SELECT {MATCH_FIELDS} {MATCH_FROM}"
BEST_MATCHES = f"""
    SELECT DISTINCT ON (candidate_id) matches.*,
      CASE WHEN score<=25 THEN '0-25'
           WHEN score<=50 THEN '25-50'
           WHEN score<=75 THEN '50-75'
           ELSE '75-100' END AS score_band
    FROM ({MATCHES}) matches
    WHERE status='scored' AND score IS NOT NULL AND active
    ORDER BY candidate_id,score DESC,resume_revision_id,job_revision_id
"""
MATCH_DETAILS = f"""
    SELECT {MATCH_FIELDS},
      CASE WHEN m.status='needs_review' AND m.score IS NULL THEN r.extracted_data END AS cv_review,
      CASE WHEN m.status='needs_review' AND m.score IS NULL THEN j.extracted_data END AS jd_review
    {MATCH_FROM}
    AND m.resume_revision_id=%s AND m.job_revision_id=%s
"""

type ScoreBand = Literal["0-25", "25-50", "50-75", "75-100"]


def score_distribution(connection: Connection, tenant: UUID) -> dict[str, int]:
    rows = connection.execute(
        f"SELECT score_band,count(*) AS total FROM ({BEST_MATCHES}) best GROUP BY score_band",
        (tenant,),
    ).fetchall()
    return {row["score_band"]: row["total"] for row in rows}


def _review_action(row: Row) -> Literal["queue", "manual_review"] | None:
    if row["status"] != "scored" or row["score"] is None or not row["active"] or row["decided"]:
        return None
    return "queue" if enters_review(row["score"]) else "manual_review"


class HRReview:
    def __init__(self, database: SharedDatabase) -> None:
        self.database = database

    def matches(self, tenant: UUID, limit: int, offset: int, *, mode: str = "pending") -> list[Row]:
        result = self.matches_page(tenant, limit, offset, mode=mode)
        return [dict(item) for item in result["items"]]

    def matches_page(
        self,
        tenant: UUID,
        limit: int,
        offset: int,
        *,
        mode: str = "pending",
        sort: Literal["score", "date"] = "score",
        direction: Literal["asc", "desc"] = "desc",
        jd: UUID | None = None,
        cv: UUID | None = None,
        run: UUID | None = None,
        score_band: ScoreBand | None = None,
    ) -> Row:
        filtering: sql.Composable
        if mode == "history":
            filtering = sql.SQL("status='scored'")
        elif mode == "uncertain":
            filtering = sql.SQL("status='needs_review' AND active")
        else:
            filtering = sql.SQL("status='scored' AND score>%s AND active AND NOT decided")
        order = sql.SQL("{} {} NULLS LAST,resume_revision_id,job_revision_id").format(
            sql.SQL("coalesce(scored_at,created_at)" if sort == "date" else "score"),
            sql.SQL("ASC" if direction == "asc" else "DESC"),
        )
        values = (tenant, REVIEW_THRESHOLD) if mode == "pending" else (tenant,)
        source = BEST_MATCHES if score_band else MATCHES
        if score_band:
            filtering += sql.SQL(" AND score_band=%s")
            values = (*values, score_band)
        query = sql.SQL("""
            SELECT * FROM ({query}) AS matches WHERE {filtering}
                AND (%s::uuid IS NULL OR job_revision_id=%s)
                AND (%s::uuid IS NULL OR resume_revision_id=%s)
                AND (%s::text IS NULL OR EXISTS (
                    SELECT 1 FROM frontdesk.audit_events e WHERE e.tenant_id=%s
                      AND e.event_type IN (
                          'phase2.cv_matching.selected','phase2.jd_matching.selected'
                      )
                      AND e.after_data->>'job'=%s
                      AND ((e.event_type='phase2.cv_matching.selected'
                            AND e.target_id=matches.resume_revision_id
                            AND (e.after_data->'targets' ? matches.job_revision_id::text
                              OR e.after_data->'uncertain_targets' ? matches.job_revision_id::text))
                        OR (e.event_type='phase2.jd_matching.selected'
                            AND e.target_id=matches.job_revision_id
                            AND (e.after_data->'targets' ? matches.resume_revision_id::text
                              OR e.after_data->'uncertain_targets'
                                   ? matches.resume_revision_id::text)
                        ))
                ))
        """).format(query=sql.SQL(source), filtering=filtering)
        run_key = str(run) if run is not None else None
        with self.database.transaction() as connection:
            return page_result(
                connection,
                query,
                (*values, jd, jd, cv, cv, run_key, tenant, run_key),
                order,
                limit,
                offset,
            )

    def details(self, tenant: UUID, cv: UUID, jd: UUID) -> Row:
        with self.database.transaction() as connection:
            row = connection.execute(MATCH_DETAILS, (tenant, cv, jd)).fetchone()
        if row is None:
            raise missing()
        cv_review = row.pop("cv_review")
        jd_review = row.pop("jd_review")
        if row["status"] == "needs_review" and row["score"] is None:
            context = next(
                (entry for entry in row["evidence"] if entry.get("kind") == "retrieval"), None
            )
            if context is not None:
                row["evidence_review"] = evidence_review(
                    context, cv_review or {}, jd_review or {}, row["created_at"]
                )
        action = _review_action(row)
        row["actionable"] = action == "queue"
        row["manual_accept_available"] = action == "manual_review"
        return row

    def decide(self, identity: ActorIdentity, cv: UUID, jd: UUID, decision: DecideMatch) -> Row:
        tenant = identity.tenant_id
        audit_id = uuid5(cv, str(jd))
        with self.database.transaction() as connection:
            member = ensure_member(connection, identity)
            lock(connection, f"phase2-decision:{tenant}:{audit_id}")
            previous = connection.execute(
                """SELECT id,after_data,reason,occurred_at,actor_member_id
                   FROM frontdesk.audit_events WHERE tenant_id=%s AND id=%s
                     AND event_type='phase2.match.decided'""",
                (tenant, audit_id),
            ).fetchone()
            if previous:
                if previous["after_data"]["decision"] != decision.decision:
                    raise AppError("MATCH_ALREADY_REVIEWED", "A decision already exists.", 409)
                return previous
            row = connection.execute(
                MATCHES + " AND m.resume_revision_id=%s AND m.job_revision_id=%s",
                (tenant, cv, jd),
            ).fetchone()
            if not row:
                raise missing()
            source = "manual_review" if decision.manual_review else "queue"
            if decision.manual_review and decision.decision != "accept":
                raise AppError("INVALID_MANUAL_DECISION", "Manual review can only shortlist.", 422)
            if _review_action(row) != source or not pair_is_current(connection, tenant, cv, jd):
                raise AppError(
                    "MATCH_NOT_ELIGIBLE", "This match is unavailable for this decision.", 409
                )
            application_id = None
            question_bank_opening = None
            if decision.decision == "accept":
                app = connection.execute(
                    """INSERT INTO frontdesk.applications
                       (tenant_id,candidate_id,opening_id,resume_revision_id,job_revision_id,
                        stage,shortlisted_by_member_id,shortlisted_at)
                       VALUES (%s,%s,%s,%s,%s,'shortlisted',%s,now())
                       ON CONFLICT (tenant_id,candidate_id,opening_id)
                         WHERE stage NOT IN ('rejected','withdrawn','archived')
                       DO UPDATE SET
                         stage=CASE WHEN applications.stage='review' THEN 'shortlisted'
                                    ELSE applications.stage END,
                         shortlisted_by_member_id=CASE WHEN applications.stage='review' THEN
                            EXCLUDED.shortlisted_by_member_id
                            ELSE applications.shortlisted_by_member_id END,
                         resume_revision_id=CASE WHEN applications.stage='review' THEN
                            EXCLUDED.resume_revision_id ELSE applications.resume_revision_id END,
                         job_revision_id=CASE WHEN applications.stage='review' THEN
                            EXCLUDED.job_revision_id ELSE applications.job_revision_id END,
                         shortlisted_at=CASE WHEN applications.stage='review' THEN now()
                                            ELSE applications.shortlisted_at END,
                         updated_at=now()
                       RETURNING id""",
                    (tenant, row["candidate_id"], row["opening_id"], cv, jd, member),
                ).fetchone()
                application_id = str(app["id"]) if app else None
                if application_id:
                    opening = row["opening_id"]
                    missing_bank = connection.execute(
                        """SELECT 1 FROM frontdesk.job_openings o
                           JOIN frontdesk.job_revisions j ON (j.tenant_id,j.opening_id)=
                             (o.tenant_id,o.id)
                           WHERE o.tenant_id=%s AND o.id=%s AND j.id=%s
                             AND coalesce(o.screening_question_set_id,j.question_set_id) IS NULL""",
                        (tenant, opening, jd),
                    ).fetchone()
                    if missing_bank and append(
                        connection,
                        AuditEvent(
                            uuid5(opening, "question-bank-needed"),
                            tenant,
                            member,
                            "ats.question_bank_needed",
                            "opening",
                            opening,
                            {"application_id": application_id},
                        ),
                    ):
                        question_bank_opening = str(opening)
            audit = {
                "decision": decision.decision,
                "cv": str(cv),
                "jd": str(jd),
                "application_id": application_id,
                "score": str(row["score"]),
                "source": source,
                "question_bank_opening": question_bank_opening,
            }
            result = append(
                connection,
                AuditEvent(
                    audit_id,
                    tenant,
                    member,
                    "phase2.match.decided",
                    "cv_match",
                    audit_id,
                    audit,
                    decision.reason.strip(),
                ),
            )
            if result is None:
                raise missing()
            return result
