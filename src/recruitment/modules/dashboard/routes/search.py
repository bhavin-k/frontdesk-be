from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import Text, cast, or_, select

from recruitment.common.api.services import Services
from recruitment.common.models.candidate import Candidate
from recruitment.common.models.opening import Opening
from recruitment.modules.auth.routes.dependencies import Actor

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", tags=["Company search"])


@router.get("/search")
def search(
    tenant_id: UUID, actor: Actor, services: Services, q: Annotated[str, Query(max_length=200)] = ""
) -> dict[str, Any]:
    term = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{term}%"
    with services.tenants.scope(actor, tenant_id) as s:
        jobs = select(Opening).order_by(Opening.created_at.desc(), Opening.id).limit(10)
        people = select(Candidate).order_by(Candidate.created_at.desc(), Candidate.id).limit(10)
        if term:
            jobs = jobs.where(
                or_(
                    Opening.title.ilike(pattern, escape="\\"),
                    cast(Opening.details, Text).ilike(pattern, escape="\\"),
                )
            )
            people = people.where(cast(Candidate.profile, Text).ilike(pattern, escape="\\"))
        return {
            "items": [
                {
                    "id": row.id,
                    "kind": "opening",
                    "name": row.title,
                    "description": row.status,
                    "href": f"/dashboard/openings/{row.id}",
                }
                for row in s.scalars(jobs)
            ]
            + [
                {
                    "id": row.id,
                    "kind": "candidate",
                    "name": row.profile.get("name") or "Candidate",
                    "description": row.profile.get("email") or "Candidate profile",
                    "href": f"/dashboard/candidates/{row.id}",
                }
                for row in s.scalars(people)
            ],
            "limit_per_type": 10,
        }
