from typing import Annotated
from uuid import UUID

from fastapi import Query
from pydantic import Field

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.common.services.observability import annotate
from recruitment.modules.bulk_intake.services.identity import ensure_member
from recruitment.modules.bulk_intake.services.job_tracing import trace_recruiter_action
from recruitment.modules.document_processing.schemas.documents import Contract, DocumentFacts
from recruitment.modules.jd_indexing.models.catalog import list_jobs
from recruitment.modules.jd_indexing.schemas.catalog import (
    JobCatalogQuery,
    OpeningFormInput,
    OpeningStatusChange,
)


class Publish(Contract):
    revision_id: UUID


class Revise(Publish):
    facts: DocumentFacts
    additional_details: str | None = Field(default=None, max_length=4000)


def catalog(filters: Annotated[JobCatalogQuery, Query()], hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        return list_jobs(connection, hr.tenant_id, filters)


def create_opening(payload: OpeningFormInput, hr: HR, feature: Feature) -> Row:
    return feature.jobs.create_form(hr, payload)


def draft(opening: UUID, hr: HR, feature: Feature) -> Row:
    return feature.jobs.draft(hr.tenant_id, opening)


def change_status(opening: UUID, payload: OpeningStatusChange, hr: HR, feature: Feature) -> Row:
    return feature.jobs.change_status(hr, opening, payload)


def revise(opening: UUID, request: Revise, hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        member = ensure_member(connection, hr)
    revision = feature.jobs.revise(
        hr.tenant_id,
        opening,
        request.revision_id,
        member,
        request.facts,
        request.additional_details,
    )
    return {"revision_id": revision}


def publish(opening: UUID, request: Publish, hr: HR, feature: Feature) -> Row:
    with trace_recruiter_action(
        feature.telemetry, "phase2.request_publication", hr.tenant_id, request.revision_id
    ) as observation:
        result = feature.jobs.publish(hr.tenant_id, opening, request.revision_id)
        annotate(observation, output={"status": result["status"]})
        return result
