import re
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase
from recruitment.common.services.observability import Observation, TraceValue, annotate, observe
from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.core.errors import ProviderError
from recruitment.modules.bulk_intake.models.records import enqueue, update_asset
from recruitment.modules.cv_matching.adapters.embeddings import EMBEDDING_VERSION, SarvamEmbeddings
from recruitment.modules.cv_matching.models.revisions import retrieve, revision_row
from recruitment.modules.cv_matching.schemas.assessment import (
    FINAL_CANDIDATES,
    ROLE_CANDIDATES,
    MatchGrade,
    ProjectAssessments,
    RoleAssessment,
    RoleAssessments,
    eligible_experience,
    enters_review,
    grade_score,
)
from recruitment.modules.cv_matching.services.match_tracing import ranked_documents
from recruitment.modules.document_processing.schemas.documents import DocumentFacts
from recruitment.modules.document_processing.services.processor import normalized, prompt

ROLE_ORDER = {"equivalent": 0, "related": 1, "adjacent": 2}
PROJECT_ORDER = {"concrete": 0, "partial": 1, "unsupported": 2}
ASSESSMENT_BATCH_SIZE = 8
SEARCH_CHAR_BUDGET = 10_000
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")
PHONE = re.compile(r"(?<!\w)\+?\d(?:[ .()\-]*\d){8,14}(?!\w)")


def scrub(value: str, facts: DocumentFacts) -> str:
    for private in (facts.name, facts.email, facts.phone):
        if private and private.strip():
            value = re.sub(
                r"(?<!\w)" + re.escape(private.strip()) + r"(?!\w)",
                "[redacted]",
                value,
                flags=re.IGNORECASE,
            )
    return PHONE.sub("[redacted]", EMAIL.sub("[redacted]", value))


def search_content(facts: DocumentFacts) -> str:
    duties = [
        line
        for item in facts.employment
        for line in (
            item.role,
            item.specialization,
            item.seniority,
            *item.responsibilities,
        )
    ]
    content = "\n".join(
        (
            facts.title,
            *facts.roles,
            *facts.responsibilities,
            *duties,
            *facts.skills,
            *facts.certifications,
            *facts.required,
            *(project.implementation for project in facts.projects),
        )
    )
    return scrub(content, facts)[:SEARCH_CHAR_BUDGET]


def query_terms(facts: DocumentFacts, *, redact: bool = False) -> str:
    # OR keeps literal matches for rare tools even if the recruiter uses different role wording.
    text = " ".join(
        (
            *facts.roles,
            *facts.skills,
            *facts.certifications,
            *(entry.role for entry in facts.employment),
        )
    )
    if redact:
        text = scrub(text, facts).replace("[redacted]", "")
    terms = dict.fromkeys(re.findall(r"[\w+#.]+", text.casefold()))
    return " OR ".join(list(terms)[:ROLE_CANDIDATES])


def facts_for(row: Row) -> DocumentFacts:
    return DocumentFacts.model_validate(row["extracted_data"]["facts"])


def compact(facts: DocumentFacts) -> Row:
    # Keep the original employment positions so the experience check can mark relevant intervals.
    payload = facts.model_dump(mode="json", exclude={"name", "email", "phone"})
    for item in payload["employment"]:
        item["responsibilities"] = item["responsibilities"][:8]
    return payload


def indexed_cv(connection: Connection, tenant: UUID, row: Row, search: str, vector: str) -> None:
    candidate, revision = row["candidate_id"], row["id"]
    connection.execute(
        "SELECT id FROM frontdesk.candidates WHERE tenant_id=%s AND id=%s FOR UPDATE",
        (tenant, candidate),
    )
    latest = connection.execute(
        "SELECT max(revision) AS revision FROM frontdesk.resume_revisions "
        "WHERE tenant_id=%s AND candidate_id=%s AND extraction_status='ready'",
        (tenant, candidate),
    ).fetchone()
    if latest and latest["revision"] != row["revision"]:
        if row["source_asset_id"]:
            update_asset(
                connection,
                tenant,
                row["source_asset_id"],
                status="ready",
                code="SUPERSEDED_REVISION",
            )
        return
    connection.execute(
        """UPDATE frontdesk.resume_revisions SET is_searchable=false
           WHERE tenant_id=%s AND candidate_id=%s AND is_searchable""",
        (tenant, candidate),
    )
    connection.execute(
        """UPDATE frontdesk.resume_revisions SET is_searchable=true,search_text=%s,
           embedding=%s::vector,embedding_model=%s WHERE tenant_id=%s AND id=%s""",
        (search, vector, EMBEDDING_VERSION, tenant, revision),
    )
    enqueue(
        connection,
        tenant,
        "match_cv",
        f"retrieve-cv:{revision}",
        {"action": "retrieve_cv", "revision": str(revision)},
    )


class Matcher:
    def __init__(
        self, database: SharedDatabase, sarvam: SarvamDocuments, embeddings: SarvamEmbeddings
    ) -> None:
        self.database = database
        self.sarvam = sarvam
        self.embeddings = embeddings

    def shortlist(
        self,
        tenant: UUID,
        revision: UUID,
        *,
        reverse: bool,
        on_retrieved: Callable[[int], None] | None = None,
        new_pairs_only: bool = False,
    ) -> tuple[Row, list[tuple[UUID, UUID, Row]], list[tuple[UUID, UUID, Row]]]:
        direction = "jd_to_cv" if reverse else "cv_to_jd"
        with observe(
            "phase2.shortlist",
            input_fields={
                "direction": direction,
                "source_revision_id": str(revision),
                "top_k": ROLE_CANDIDATES,
                "grading_limit": FINAL_CANDIDATES,
            },
        ) as selection:
            return self._shortlist(
                tenant, revision, reverse, on_retrieved, selection, new_pairs_only
            )

    def _shortlist(
        self,
        tenant: UUID,
        revision: UUID,
        reverse: bool,
        on_retrieved: Callable[[int], None] | None,
        selection: Observation | None,
        new_pairs_only: bool,
    ) -> tuple[Row, list[tuple[UUID, UUID, Row]], list[tuple[UUID, UUID, Row]]]:
        with self.database.transaction() as connection:
            source = revision_row(connection, tenant, revision, cv=not reverse)
        if not source["is_searchable"]:
            annotate(
                selection,
                output={"status": "source_not_searchable", "candidates": [], "finalists": []},
            )
            return source, [], []
        source_facts = facts_for(source)
        query_vector = self.embeddings.embed_query(search_content(source_facts))
        direction = "jd_to_cv" if reverse else "cv_to_jd"
        keywords = query_terms(source_facts)
        with observe(
            "phase2.hybrid_retrieval",
            as_type="retriever",
            input_fields={
                "direction": direction,
                "source_revision_id": str(revision),
                "top_k": ROLE_CANDIDATES,
                "keywords": query_terms(source_facts, redact=True),
                "embedding_version": EMBEDDING_VERSION,
            },
            direction=direction,
        ) as search:
            with self.database.transaction() as connection:
                rows = retrieve(
                    connection,
                    tenant,
                    keywords,
                    query_vector,
                    jobs=not reverse,
                )
                tracked: set[UUID] = set()
                if new_pairs_only and not reverse and rows:
                    tracked = {
                        row["job_revision_id"]
                        for row in connection.execute(
                            """SELECT job_revision_id FROM frontdesk.cv_matches
                               WHERE tenant_id=%s AND resume_revision_id=%s
                                 AND job_revision_id=ANY(%s)""",
                            (tenant, revision, [row["id"] for row in rows]),
                        ).fetchall()
                    }
            if search is not None:
                annotate(
                    search,
                    output={
                        "retrieved": len(rows),
                        "score_type": "reciprocal_rank_fusion",
                        "documents": ranked_documents(rows, jobs=not reverse),
                    },
                    retrieved=len(rows),
                )
        if on_retrieved is not None:
            on_retrieved(len(rows))

        ranks = {row["id"]: rank for rank, row in enumerate(rows, start=1)}
        candidates = {row["id"]: facts_for(row) for row in rows if row["id"] not in tracked}
        ids = list(candidates)
        roles: dict[UUID, RoleAssessment] = {}
        for start in range(0, len(ids), ASSESSMENT_BATCH_SIZE):
            batch = ids[start : start + ASSESSMENT_BATCH_SIZE]
            response = self.sarvam.generate(
                RoleAssessments,
                prompt("phase2-role-v1.txt"),
                [data_part(self.assessment_input(source_facts, candidates, batch, reverse))],
            )
            if not complete_ids([item.revision_id for item in response.items], batch):
                raise ProviderError("INVALID_ROLE_ASSESSMENT", retryable=True)
            roles.update((item.revision_id, item) for item in response.items)

        selected: dict[UUID, Row] = {}
        uncertain: list[tuple[UUID, UUID, Row]] = []
        decisions: dict[UUID, dict[str, TraceValue]] = {}
        for other in ids:
            rank = ranks[other]
            role = roles[other]
            cv, jd = (
                (candidates[other], source_facts) if reverse else (source_facts, candidates[other])
            )
            if any(index < 0 or index >= len(cv.employment) for index in role.relevant_employment):
                raise ProviderError("INVALID_ROLE_ASSESSMENT", retryable=True)
            result, evidence = eligible_experience(cv, jd, role, datetime.now(UTC).date())
            context = {
                "kind": "retrieval",
                "role_percent": role.percent,
                "role": role.role,
                "role_reason": role.rationale,
                "experience": result,
                **evidence,
                "rank": rank,
            }
            if role.role == "unrelated" or result == "below":
                decision = "filtered"
            elif role.role == "uncertain" or result == "uncertain":
                uncertain.append(pair(revision, other, context, reverse))
                decision = "needs_review"
            else:
                selected[other] = context
                decision = "outside_grading_limit"
            if selection is not None:
                decisions[other] = {
                    "revision_id": str(other),
                    "retrieval_rank": rank,
                    "role": role.role,
                    "role_match_percent": role.percent,
                    "experience": result,
                    **evidence,
                    "decision": decision,
                }
        finalists = list(selected)
        for start in range(0, len(finalists), ASSESSMENT_BATCH_SIZE):
            batch = finalists[start : start + ASSESSMENT_BATCH_SIZE]
            grades = self.sarvam.generate(
                ProjectAssessments,
                prompt("phase2-project-v1.txt"),
                [data_part(self.assessment_input(source_facts, candidates, batch, reverse))],
            )
            if not complete_ids([item.revision_id for item in grades.items], batch):
                raise ProviderError("INVALID_PROJECT_ASSESSMENT", retryable=True)
            for item in grades.items:
                selected[item.revision_id].update(
                    project_depth=item.depth, project_reason=item.rationale
                )
                if selection is not None:
                    decisions[item.revision_id]["project_depth"] = item.depth
        finalists.sort(
            key=lambda other: (
                ROLE_ORDER[selected[other]["role"]],
                PROJECT_ORDER[selected[other]["project_depth"]],
                -selected[other]["role_percent"],
                selected[other]["rank"],
                str(other),
            )
        )
        finalists = finalists[:FINAL_CANDIDATES]
        if selection is not None:
            for rank, other in enumerate(finalists, start=1):
                decisions[other]["decision"] = "selected"
                decisions[other]["shortlist_rank"] = rank
            annotate(
                selection,
                output={
                    "candidates": list(decisions.values()),
                    "finalists": [str(other) for other in finalists],
                    "needs_review": len(uncertain),
                    "previously_tracked": len(tracked),
                },
                finalists=len(finalists),
                needs_review=len(uncertain),
            )
        return (
            source,
            [pair(revision, other, selected[other], reverse) for other in finalists],
            uncertain,
        )

    @staticmethod
    def assessment_input(
        source: DocumentFacts,
        candidates: dict[UUID, DocumentFacts],
        batch: list[UUID],
        reverse: bool,
    ) -> Row:
        return {
            "source_type": "jd" if reverse else "cv",
            "source": compact(source),
            "compare": [
                {"revision_id": str(item), "facts": compact(candidates[item])} for item in batch
            ],
        }

    def grade(self, tenant: UUID, cv_id: UUID, jd_id: UUID) -> MatchGrade | None:
        with self.database.transaction() as connection:
            cv = revision_row(connection, tenant, cv_id, cv=True)
            jd = revision_row(connection, tenant, jd_id, cv=False)
            if not pair_is_current(connection, tenant, cv_id, jd_id):
                return None
            context = connection.execute(
                """SELECT evidence FROM frontdesk.cv_matches WHERE tenant_id=%s
                   AND resume_revision_id=%s AND job_revision_id=%s""",
                (tenant, cv_id, jd_id),
            ).fetchone()
        cv_facts = facts_for(cv)
        pages = {
            page["number"]: scrub(page["text"], cv_facts) for page in cv["extracted_data"]["pages"]
        }
        grade = self.sarvam.generate(
            MatchGrade,
            prompt("phase2-grade-v1.txt"),
            [
                data_part(
                    {
                        "cv_pages": [{"page": page, "text": text} for page, text in pages.items()],
                        "jd_text": jd["description_text"],
                        "approved_jd": compact(facts_for(jd)),
                        "eligibility": context["evidence"] if context else [],
                    }
                )
            ],
            final=True,
            max_tokens=16_384,
        )
        if any(
            normalized(item.quote) not in normalized(pages.get(item.page, ""))
            for item in grade.evidence
        ):
            raise ProviderError("UNSUPPORTED_GRADE_EVIDENCE", retryable=True)
        return grade


def complete_ids(actual: list[UUID], expected: list[UUID]) -> bool:
    return len(actual) == len(expected) and set(actual) == set(expected)


def pair(source: UUID, other: UUID, context: Row, reverse: bool) -> tuple[UUID, UUID, Row]:
    return (other, source, context) if reverse else (source, other, context)


def pair_is_current(connection: Connection, tenant: UUID, cv: UUID, jd: UUID) -> bool:
    row = connection.execute(
        """SELECT 1 FROM frontdesk.resume_revisions r
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
           JOIN frontdesk.job_revisions j ON j.tenant_id=r.tenant_id
           JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(j.tenant_id,j.opening_id)
           WHERE r.tenant_id=%s AND r.id=%s AND j.id=%s AND r.is_searchable AND j.is_searchable
             AND o.status='open' AND (o.deadline_at IS NULL OR o.deadline_at > now())
             AND (c.retention_expires_at IS NULL OR c.retention_expires_at > now())""",
        (tenant, cv, jd),
    ).fetchone()
    return row is not None


def save_pairs(
    connection: Connection,
    tenant: UUID,
    pairs: list[tuple[UUID, UUID, Row]],
    uncertain: list[tuple[UUID, UUID, Row]],
    *,
    reverse: bool,
    new_pairs_only: bool = False,
) -> list[UUID]:
    targets = []
    for status, entries in (("queued", pairs), ("needs_review", uncertain)):
        for cv, jd, context in entries:
            if not pair_is_current(connection, tenant, cv, jd):
                continue
            inserted = connection.execute(
                """INSERT INTO frontdesk.cv_matches
                   (tenant_id,resume_revision_id,job_revision_id,status,retrieval_rank,evidence)
                   VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING status""",
                (tenant, cv, jd, status, context["rank"], Jsonb([context])),
            ).fetchone()
            if inserted and status == "queued":
                enqueue(
                    connection,
                    tenant,
                    "match_cv",
                    f"grade:{cv}:{jd}",
                    {"action": "grade", "cv": str(cv), "jd": str(jd)},
                )
            if status == "queued" and (inserted or not new_pairs_only):
                targets.append(cv if reverse else jd)
    return targets


def save_grade(
    connection: Connection, tenant: UUID, cv: UUID, jd: UUID, grade: MatchGrade | None
) -> str:
    if grade is None or not pair_is_current(connection, tenant, cv, jd):
        connection.execute(
            """UPDATE frontdesk.cv_matches SET status='failed',reason='Revision superseded.'
               WHERE tenant_id=%s AND resume_revision_id=%s AND job_revision_id=%s
                 AND status='queued'""",
            (tenant, cv, jd),
        )
        return "superseded"
    evidence = [item.model_dump(mode="json") for item in grade.evidence]
    result = connection.execute(
        """UPDATE frontdesk.cv_matches SET status='scored',score=%s,reason=%s,
                  evidence=evidence || %s,model_id='glm5.3',prompt_version='phase2-grade-v1',
                  rubric_version='phase2-grade-v1',scored_at=now()
           WHERE tenant_id=%s AND resume_revision_id=%s AND job_revision_id=%s
             AND status='queued'""",
        (
            grade_score(grade.score),
            grade.reason,
            Jsonb([*evidence, {"kind": "gaps", "items": grade.gaps}]),
            tenant,
            cv,
            jd,
        ),
    )
    if not result.rowcount:
        return "already_processed"
    return "hr_review" if enters_review(grade.score) else "score_history"
