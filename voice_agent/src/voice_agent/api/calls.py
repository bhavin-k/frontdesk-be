"""Authenticated entry point for manually submitting a fixture booking."""

from uuid import UUID

from fastapi import APIRouter, HTTPException

from voice_agent.adapters.attempts import Attempts
from voice_agent.api.auth import internal_router
from voice_agent.core.config import Settings
from voice_agent.modules.screening.contracts import Contract


class CallRequest(Contract):
    """Identify a frozen screening and an eligible booking."""

    screening_id: UUID
    booking_id: UUID


def routes(settings: Settings, attempts: Attempts) -> APIRouter:
    """Enable the fixture call API only when an internal token is configured."""
    router = internal_router(settings)
    if router is None:
        return APIRouter()

    @router.post("/calls", status_code=202)
    async def queue_call(payload: CallRequest) -> dict[str, UUID]:
        try:
            attempt_id = await attempts.queue(payload.screening_id, payload.booking_id)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {"attempt_id": attempt_id}

    @router.get("/calls/{attempt_id}/trace")
    async def get_trace(attempt_id: UUID) -> dict[str, object]:
        trace = await attempts.trace(attempt_id)
        if trace is None:
            raise HTTPException(404, "Fixture call unavailable.")
        return trace

    return router
