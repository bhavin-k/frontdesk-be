"""Reconcile selected legacy recruitment records into the locked schema."""

import argparse
import json
import sys
from decimal import ROUND_CEILING, Decimal
from urllib.parse import urlsplit
from uuid import UUID, uuid5

from psycopg.types.json import Jsonb
from sqlalchemy import select

from recruitment.common.models.candidate import Candidate
from recruitment.common.models.database import Connection, Row
from recruitment.common.models.opening import Opening
from recruitment.common.services.database import SharedDatabase
from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.config import Settings, is_local_postgres_host
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.bulk_intake.services.identity import (
    ActorIdentity,
    ensure_member,
    legacy_identity,
)
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.document_processing.schemas.documents import DocumentFacts
from recruitment.modules.jd_indexing.services.publication import data_payload
from recruitment.modules.openings.services.openings import job_description


def months(years: float | None) -> int | None:
    if years is None:
        return None
    return int((Decimal(str(years)) * 12).to_integral_value(rounding=ROUND_CEILING))


def snapshot(
    tenancy: TenancyService, actor: Principal, tenant: UUID
) -> tuple[list[Row], list[Row]]:
    with tenancy.scope(actor, tenant) as session:
        candidates = [
            {
                "id": item.id,
                "email": str(item.profile.get("email") or "").strip().casefold(),
                "name": item.profile.get("name"),
            }
            for item in session.scalars(select(Candidate).where(Candidate.tenant_id == tenant))
        ]
        openings = [
            {
                "id": item.id,
                "title": item.title,
                "description": item.job_description,
                "details": item.details,
                "status": item.status,
            }
            for item in session.scalars(select(Opening).where(Opening.tenant_id == tenant))
        ]
    return candidates, openings


def imported_jd(row: Row) -> DocumentFacts:
    original = job_description(row["title"], row["description"], row["details"])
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


def reconcile_candidates(
    connection: Connection, tenant: UUID, rows: list[Row], *, apply: bool
) -> list[Row]:
    issues = []
    emails = set()
    for row in rows:
        email = row["email"]
        existing = connection.execute(
            """SELECT id,email FROM frontdesk.candidates
               WHERE tenant_id=%s AND (id=%s OR email=%s)""",
            (tenant, row["id"], email),
        ).fetchall()
        if "@" not in email:
            issues.append({"id": row["id"], "code": "MISSING_EMAIL"})
            continue
        if email in emails or any(
            item["id"] != row["id"] or item["email"] != email for item in existing
        ):
            issues.append({"id": row["id"], "code": "CANDIDATE_COLLISION"})
            continue
        emails.add(email)
        if apply and not existing:
            connection.execute(
                """INSERT INTO frontdesk.candidates
                   (tenant_id,id,email,full_name,retention_expires_at)
                   SELECT id,%s,%s,%s,now()+candidate_retention_days * interval '1 day'
                   FROM frontdesk.tenants WHERE id=%s""",
                (row["id"], email, row["name"], tenant),
            )
    return issues


def reconcile_openings(
    connection: Connection, identity: ActorIdentity, member: UUID | None, rows: list[Row]
) -> list[Row]:
    tenant = identity.tenant_id
    issues = []
    for row in rows:
        opening = row["id"]
        created = uuid5(opening, "phase2-import")
        existing = connection.execute(
            """SELECT o.id, a.id AS imported FROM frontdesk.job_openings o
               LEFT JOIN frontdesk.audit_events a ON a.tenant_id=o.tenant_id AND a.id=%s
               AND a.event_type='phase2.opening.imported'
               WHERE o.tenant_id=%s AND o.id=%s""",
            (created, tenant, opening),
        ).fetchone()
        if existing:
            if not existing["imported"]:
                issues.append({"id": opening, "code": "OPENING_COLLISION"})
            continue
        if not row["description"].strip():
            issues.append({"id": opening, "code": "EMPTY_JD"})
            continue
        if member is None:
            continue
        facts = imported_jd(row)
        revision = uuid5(opening, "phase2-import-revision")
        status = "draft" if row["status"] == "active" else "closed"
        connection.execute(
            """INSERT INTO frontdesk.job_openings (tenant_id,id,owner_member_id,title,status)
               VALUES (%s,%s,%s,%s,%s)""",
            (tenant, opening, member, facts.title, status),
        )
        connection.execute(
            """INSERT INTO frontdesk.job_revisions
               (tenant_id,id,opening_id,authored_by_member_id,revision,description_text,
                extracted_data,extractor_version,shortlist_threshold)
               VALUES (%s,%s,%s,%s,1,%s,%s,'legacy-reviewed-v1',75)""",
            (
                tenant,
                revision,
                opening,
                member,
                row["description"],
                Jsonb(data_payload(facts, [{"number": 1, "text": row["description"]}])),
            ),
        )
        append(
            connection,
            AuditEvent(
                created,
                tenant,
                member,
                "phase2.opening.imported",
                "job_opening",
                opening,
                {"revision": str(revision)},
            ),
        )
        if status == "draft":
            enqueue(
                connection,
                tenant,
                "index_jd",
                f"publish:{revision}",
                {"action": "publish", "revision": str(revision)},
            )

    return issues


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--admin-user", type=UUID, required=True)
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    settings = Settings.model_validate({})
    for url in (settings.database_url, settings.auth_database_url):
        if not is_local_postgres_host(
            urlsplit(url.get_secret_value()).hostname, local_docker=settings.local_docker
        ):
            parser.error("The Phase 2 import requires a local PostgreSQL source.")
    legacy = Database(settings)
    shared = SharedDatabase(settings.phase2_database_url, local_docker=settings.local_docker)
    try:
        tenancy = TenancyService(legacy)
        actor = Principal(arguments.admin_user, UUID(int=0))
        identity = legacy_identity(tenancy, actor, arguments.tenant)
        if identity.role != "admin":
            raise AppError("FORBIDDEN", "A company administrator is required.", 403)
        candidates, openings = snapshot(tenancy, actor, arguments.tenant)
        with shared.transaction() as connection:
            member = ensure_member(connection, identity) if arguments.apply else None
            candidate_issues = reconcile_candidates(
                connection, identity.tenant_id, candidates, apply=arguments.apply
            )
            opening_issues = reconcile_openings(connection, identity, member, openings)
        sys.stdout.write(
            json.dumps(
                {
                    "applied": arguments.apply,
                    "candidate_rows": len(candidates),
                    "candidate_issues": candidate_issues,
                    "opening_rows": len(openings),
                    "opening_issues": opening_issues,
                },
                default=str,
            )
            + "\n"
        )
    finally:
        legacy.dispose()
