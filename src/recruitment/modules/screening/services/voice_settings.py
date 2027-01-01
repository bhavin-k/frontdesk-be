"""Manage a company's call voice through the voice agent, which holds the provider keys."""

import logging
from uuid import UUID, uuid4

import httpx

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.screening.schemas.voice_settings import VoiceChoice, VoiceProvider

logger = logging.getLogger(__name__)
# Shorter than the web app's 15 second limit, so HR sees this service's own message.
TIMEOUT_SECONDS = 12


def request(
    settings: Settings,
    method: str,
    tenant: UUID,
    path: str = "",
    *,
    params: dict[str, str] | None = None,
    body: Row | None = None,
) -> httpx.Response:
    unavailable = AppError(
        "VOICE_UNAVAILABLE", "Voice settings are unavailable. Try again in a minute.", 503
    )
    if not (settings.voice_agent_url and settings.voice_agent_token):
        raise unavailable
    try:
        response = httpx.request(
            method,
            f"{settings.voice_agent_url.rstrip('/')}/internal/tenants/{tenant}/voice{path}",
            headers={"Authorization": f"Bearer {settings.voice_agent_token.get_secret_value()}"},
            params=params,
            json=body,
            timeout=TIMEOUT_SECONDS,
            trust_env=False,
        )
    except httpx.HTTPError:
        logger.warning("voice_settings.agent_unreachable tenant=%s", tenant)
        raise unavailable from None
    if response.is_success:
        return response
    detail = response.json().get("detail") if response.status_code in {422, 429, 502} else None
    if not isinstance(detail, str):
        logger.warning("voice_settings.agent_error status=%s", response.status_code)
        raise unavailable
    raise AppError("VOICE_SETTINGS", detail, response.status_code)


def record(connection: Connection, hr: ActorIdentity, event: str, data: Row) -> None:
    """Audit first: a change the voice agent refuses rolls this back."""
    member = ensure_member(connection, hr)
    append(
        connection,
        AuditEvent(uuid4(), hr.tenant_id, member, event, "tenant", hr.tenant_id, data),
    )


def choose(
    database: SharedDatabase, settings: Settings, hr: ActorIdentity, choice: VoiceChoice
) -> Row:
    with database.transaction() as connection:
        record(connection, hr, "voice.changed", choice.model_dump())
        return dict(request(settings, "PUT", hr.tenant_id, body=choice.model_dump()).json())


def save_key(
    database: SharedDatabase,
    settings: Settings,
    hr: ActorIdentity,
    provider: VoiceProvider,
    key: str,
) -> Row:
    with database.transaction() as connection:
        record(connection, hr, "voice.key_saved", {"provider": provider})
        state = request(settings, "PUT", hr.tenant_id, f"/{provider}/key", body={"api_key": key})
        resolve_alerts(connection, hr.tenant_id, provider)
    return dict(state.json())


def delete_key(
    database: SharedDatabase, settings: Settings, hr: ActorIdentity, provider: VoiceProvider
) -> Row:
    with database.transaction() as connection:
        record(connection, hr, "voice.key_removed", {"provider": provider})
        state = request(settings, "DELETE", hr.tenant_id, f"/{provider}/key")
        resolve_alerts(connection, hr.tenant_id, provider)
    return dict(state.json())


def resolve_alerts(connection: Connection, tenant: UUID, provider: VoiceProvider) -> None:
    connection.execute(
        """UPDATE frontdesk.hr_alerts SET resolution='confirmed',resolved_at=now()
           WHERE tenant_id=%s AND voice_provider=%s AND resolved_at IS NULL""",
        (tenant, provider),
    )
