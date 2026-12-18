"""Openings stored in the single `frontdesk` schema, served in the legacy API shape.

The job description text lives in `job_revisions` (one row per change, re-published for
matching). Display details, screening questions and the edit counter live on the opening.
"""

from decimal import ROUND_CEILING, Decimal
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.document_processing.schemas.documents import DocumentFacts
from recruitment.modules.jd_indexing.services.publication import data_payload, queue_publication
from recruitment.modules.openings.models.openings_rules import (
    OpeningAction,
    OpeningCreate,
    OpeningUpdate,
)
from recruitment.modules.openings.services.openings import job_description

EXTRACTOR = "openings-api-v1"
# Drafts made by these paths are real openings that are still being published. Drafts from
# an uploaded JD file stay out of the list until a recruiter publishes them.
OWN_DRAFTS = ("legacy-reviewed-v1", "opening-form-v1", EXTRACTOR)
MATCHING_FIELDS = (
    "candidate_requirements",
    "total_experience_years",
    "relevant_experience_years",
    "domain_experience",
)
API_STATUS = (
    "CASE o.status WHEN 'paused' THEN 'paused' WHEN 'closed' THEN 'closed' ELSE 'active' END"
)
LATEST = """JOIN LATERAL (
    SELECT r.revision, r.description_text, r.extractor_version, r.question_set_id
    FROM frontdesk.job_revisions r
    WHERE (r.tenant_id, r.opening_id) = (o.tenant_id, o.id)
    ORDER BY r.revision DESC LIMIT 1
) j ON true"""
VISIBLE = (
    "(o.status IN ('open', 'paused', 'closed')"
    " OR (o.status = 'draft' AND j.extractor_version = ANY(%s)))"
)
SELECT = f"""SELECT o.id, o.title, o.details, o.questions, o.edit_version AS revision,
       o.created_at, {API_STATUS} AS status, o.status AS stored_status,
       j.revision AS source_revision, j.description_text AS job_description,
       j.question_set_id
FROM frontdesk.job_openings o {LATEST}
WHERE o.tenant_id = %s AND {VISIBLE}"""


def months(years: float | None) -> int | None:
    if years is None:
        return None
    return int((Decimal(str(years)) * 12).to_integral_value(rounding=ROUND_CEILING))


def facts_for(title: str, description: str, details: dict[str, Any]) -> DocumentFacts:
    original = job_description(title, description, details)
    return DocumentFacts(
        title=original.title,
        summary=original.description[:8000],
        name=None,
        email=None,
        phone=None,
        roles=[original.title],
        responsibilities=[original.description[:1200]],
        skills=[],
        certifications=[],
        education=[],
        achievements=[],
        required=[original.requirements] if original.requirements else [],
        preferred=[],
        minimum_months=months(original.min_experience_years),
        relevant_months=months(original.relevant_experience_years),
        employment=[],
        projects=[],
        missing=[],
    )


def read_model(row: Row) -> Row:
    """Shape a joined opening row like the legacy `OpeningRead` response."""
    return {
        "id": row["id"],
        "title": row["title"],
        "job_description": row["job_description"],
        "status": row["status"],
        "details": row["details"],
        "questions": row["questions"],
        "revision": row["revision"],
        "source_revision": row["source_revision"],
        "created_at": row["created_at"],
        "documents": [],
    }


class FrontdeskOpenings:
    def __init__(self, database: SharedDatabase) -> None:
        self.database = database

    def list_openings(self, tenant: UUID, limit: int, offset: int, status: str | None) -> Row:
        query = SELECT + (f" AND {API_STATUS} = %s" if status else "")
        query += " ORDER BY o.created_at DESC, o.id LIMIT %s OFFSET %s"
        values: list[Any] = [tenant, list(OWN_DRAFTS)]
        if status:
            values.append(status)
        with self.database.transaction() as connection:
            rows = connection.execute(query, (*values, limit, offset)).fetchall()
        return {"items": [read_model(row) for row in rows], "limit": limit, "offset": offset}

    def read(self, tenant: UUID, opening: UUID) -> Row:
        with self.database.transaction() as connection:
            return read_model(self._fetch(connection, tenant, opening))

    def create(
        self, identity: ActorIdentity, payload: OpeningCreate, key: str | None
    ) -> tuple[Row, bool]:
        tenant = identity.tenant_id
        opening = uuid5(NAMESPACE_URL, f"{tenant}/openings/{key}") if key else uuid4()
        details = payload.details.model_dump(mode="json")
        facts = facts_for(payload.title, payload.job_description, details)
        with self.database.transaction() as connection:
            member = ensure_member(connection, identity)
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            existing = self._find(connection, tenant, opening)
            if existing:
                same = (
                    existing["title"] == payload.title
                    and existing["job_description"] == payload.job_description
                    and existing["details"] == details
                    and existing["questions"] == payload.questions
                )
                if not same:
                    raise AppError(
                        "IDEMPOTENCY_CONFLICT",
                        "This request key was already used for a different opening.",
                        409,
                    )
                return read_model(existing), False
            connection.execute(
                """INSERT INTO frontdesk.job_openings
                   (tenant_id, id, owner_member_id, title, details, questions, deadline_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (
                    tenant,
                    opening,
                    member,
                    payload.title,
                    Jsonb(details),
                    Jsonb(payload.questions),
                    payload.details.application_deadline,
                ),
            )
            revision = self._revision(
                connection, tenant, opening, member, 1, payload, facts, question_set=None
            )
            append(
                connection,
                AuditEvent(
                    uuid4(),
                    tenant,
                    member,
                    "opening.created",
                    "job_opening",
                    opening,
                    {"revision_id": str(revision)},
                ),
            )
            return read_model(self._fetch(connection, tenant, opening)), True

    def update(self, identity: ActorIdentity, opening: UUID, payload: OpeningUpdate) -> Row:
        tenant = identity.tenant_id
        details = payload.details.model_dump(mode="json")
        with self.database.transaction() as connection:
            member = ensure_member(connection, identity)
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            row = self._locked(connection, tenant, opening, payload.expected_revision)
            if row["stored_status"] == "closed":
                raise AppError("OPENING_CLOSED", "Closed openings cannot be edited.", 409)
            changed = (
                row["title"] != payload.title
                or row["job_description"] != payload.job_description
                or any(row["details"].get(key) != details.get(key) for key in MATCHING_FIELDS)
            )
            connection.execute(
                """UPDATE frontdesk.job_openings
                   SET title = %s, details = %s, questions = %s, deadline_at = %s,
                       edit_version = edit_version + 1, updated_at = now()
                   WHERE tenant_id = %s AND id = %s""",
                (
                    payload.title,
                    Jsonb(details),
                    Jsonb(payload.questions),
                    payload.details.application_deadline,
                    tenant,
                    opening,
                ),
            )
            if changed:
                facts = facts_for(payload.title, payload.job_description, details)
                revision = self._revision(
                    connection,
                    tenant,
                    opening,
                    member,
                    row["source_revision"] + 1,
                    payload,
                    facts,
                    question_set=row["question_set_id"],
                )
                append(
                    connection,
                    AuditEvent(
                        uuid4(),
                        tenant,
                        member,
                        "opening.revised",
                        "job_opening",
                        opening,
                        {"revision_id": str(revision)},
                    ),
                )
            return read_model(self._fetch(connection, tenant, opening))

    def action(self, identity: ActorIdentity, opening: UUID, payload: OpeningAction) -> Row:
        tenant = identity.tenant_id
        with self.database.transaction() as connection:
            member = ensure_member(connection, identity)
            lock(connection, f"phase2-opening:{tenant}:{opening}")
            row = self._locked(connection, tenant, opening, payload.expected_revision)
            stored = row["stored_status"]
            if payload.action == "close":
                if stored == "closed":
                    return read_model(row)
                target = "closed"
            elif payload.action == "pause":
                if row["status"] != "active":
                    raise self._transition()
                target = "paused"
            else:
                if stored != "paused":
                    raise self._transition()
                published = connection.execute(
                    """SELECT 1 FROM frontdesk.job_revisions
                       WHERE tenant_id = %s AND opening_id = %s AND published_at IS NOT NULL""",
                    (tenant, opening),
                ).fetchone()
                target = "open" if published else "draft"
            connection.execute(
                """UPDATE frontdesk.job_openings
                   SET status = %s, edit_version = edit_version + 1, updated_at = now(),
                       opened_at = CASE WHEN %s = 'open' THEN coalesce(opened_at, now())
                                        ELSE opened_at END
                   WHERE tenant_id = %s AND id = %s""",
                (target, target, tenant, opening),
            )
            append(
                connection,
                AuditEvent(
                    uuid4(),
                    tenant,
                    member,
                    f"opening.{payload.action}",
                    "job_opening",
                    opening,
                    {"from": stored, "to": target},
                ),
            )
            return read_model(self._fetch(connection, tenant, opening))

    @staticmethod
    def _transition() -> AppError:
        return AppError(
            "INVALID_OPENING_TRANSITION", "This action is not available for the opening.", 409
        )

    @staticmethod
    def _find(connection: Connection, tenant: UUID, opening: UUID) -> Row | None:
        return connection.execute(
            SELECT + " AND o.id = %s", (tenant, list(OWN_DRAFTS), opening)
        ).fetchone()

    def _fetch(self, connection: Connection, tenant: UUID, opening: UUID) -> Row:
        row = self._find(connection, tenant, opening)
        if not row:
            raise missing()
        return row

    def _locked(self, connection: Connection, tenant: UUID, opening: UUID, expected: int) -> Row:
        row = connection.execute(
            SELECT + " AND o.id = %s FOR UPDATE OF o", (tenant, list(OWN_DRAFTS), opening)
        ).fetchone()
        if not row:
            raise missing()
        if row["revision"] != expected:
            raise AppError(
                "OPENING_REVISION_CONFLICT", "This opening changed. Reload and retry.", 409
            )
        return row

    @staticmethod
    def _revision(
        connection: Connection,
        tenant: UUID,
        opening: UUID,
        member: UUID,
        number: int,
        payload: OpeningCreate,
        facts: DocumentFacts,
        *,
        question_set: UUID | None,
    ) -> UUID:
        revision = uuid4()
        extracted = data_payload(facts, [{"number": 1, "text": payload.job_description}])
        extracted["additional_details"] = payload.details.candidate_requirements or ""
        connection.execute(
            """INSERT INTO frontdesk.job_revisions
               (tenant_id, id, opening_id, authored_by_member_id, revision, description_text,
                extracted_data, extractor_version, shortlist_threshold, question_set_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 75, %s)""",
            (
                tenant,
                revision,
                opening,
                member,
                number,
                payload.job_description,
                Jsonb(extracted),
                EXTRACTOR,
                question_set,
            ),
        )
        queue_publication(connection, tenant, revision, None)
        return revision
