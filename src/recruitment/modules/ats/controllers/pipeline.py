from typing import Annotated
from uuid import UUID

from fastapi import Query

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.ats.schemas.pipeline import (
    AlertDecision,
    ApplicationAction,
    ContactDecision,
    PipelineQuery,
    RecruiterMail,
)
from recruitment.modules.ats.services.desk import inbox, resolve_alert, review_phone
from recruitment.modules.ats.services.insights import briefing, call_results, snapshot
from recruitment.modules.ats.services.mail import compose
from recruitment.modules.ats.services.pipeline import application_details, pipeline, record_action
from recruitment.modules.screening.schemas.catalog import CallInsightsQuery


def list_pipeline(filters: Annotated[PipelineQuery, Query()], hr: HR, feature: Feature) -> Row:
    return pipeline(feature.database, hr.tenant_id, filters)


def application_details_view(application: UUID, hr: HR, feature: Feature) -> Row:
    return {
        **application_details(feature.database, hr.tenant_id, application),
        "mail_test_mode": bool(feature.settings and feature.settings.composio_mode == "fake"),
        "ai_calls_enabled": bool(feature.settings and feature.settings.ats_dial_enabled),
    }


def application_action(
    application: UUID, payload: ApplicationAction, hr: HR, feature: Feature
) -> Row:
    return record_action(feature.database, hr, application, payload, feature.settings)


def hiring_insights(hr: HR, feature: Feature) -> Row:
    return snapshot(feature.database, hr.tenant_id)


def call_insights(filters: Annotated[CallInsightsQuery, Query()], hr: HR, feature: Feature) -> Row:
    return call_results(feature.database, hr.tenant_id, filters)


def hiring_briefing(hr: HR, feature: Feature) -> Row:
    metrics = snapshot(feature.database, hr.tenant_id)
    try:
        result = briefing(feature.worker.documents.sarvam, metrics)
    except ProviderError as error:
        raise AppError(
            error.code, "The AI briefing is temporarily unavailable. Try again.", 503
        ) from error
    return {**result.model_dump(mode="json"), "as_of": metrics["as_of"]}


def hr_inbox(hr: HR, feature: Feature) -> Row:
    return inbox(feature.database, hr.tenant_id)


def alert_decision(alert: UUID, payload: AlertDecision, hr: HR, feature: Feature) -> Row:
    return resolve_alert(feature.database, hr, alert, payload)


def phone_decision(candidate: UUID, payload: ContactDecision, hr: HR, feature: Feature) -> Row:
    return review_phone(feature.database, hr, candidate, payload)


def send_message(application: UUID, payload: RecruiterMail, hr: HR, feature: Feature) -> Row:
    if not feature.settings:
        raise AppError("EMAIL_DISABLED", "Configure an inbox first.", 409)
    return compose(feature.database, hr, feature.settings, application, payload)
