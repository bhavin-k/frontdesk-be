"""Authenticate Plivo callbacks and route inbound and outbound calls."""

import asyncio
import logging
from contextlib import suppress
from typing import Literal
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field, ValidationError

from voice_agent.adapters.attempts import TERMINAL_STATUSES
from voice_agent.adapters.plivo import (
    MEDIA_SAMPLE_RATE,
    TERMINAL_CARRIER_STATES,
    answer_xml,
    inbound_greeting_xml,
    is_signed,
)
from voice_agent.core.config import Settings, india_phone
from voice_agent.modules.screening.call_service import CallService

logger = logging.getLogger(__name__)
MAX_WEBHOOK_BYTES = 16384
START_TIMEOUT_SECONDS = 5


class Callback(BaseModel):
    """The signed call fields used by the Plivo webhooks."""

    call_id: UUID = Field(alias="CallUUID")
    direction: Literal["inbound", "outbound"] = Field(alias="Direction")
    status: str = Field(default="", alias="CallStatus", max_length=40)
    to: str = Field(alias="To", min_length=1, max_length=32)


class MachineDetection(BaseModel):
    """The signed result of Plivo's asynchronous answering-machine detection."""

    call_id: UUID = Field(alias="CallUUID")
    machine: bool = Field(alias="Machine")


class MediaFormat(BaseModel):
    encoding: Literal["audio/x-mulaw"]
    sample_rate: int = Field(alias="sampleRate")


class StreamStart(BaseModel):
    """Read the metadata sent over an authenticated Plivo socket."""

    call_id: UUID = Field(alias="callId")
    stream_id: UUID = Field(alias="streamId")
    account_id: str = Field(alias="accountId", max_length=128, coerce_numbers_to_str=True)
    media_format: MediaFormat = Field(alias="mediaFormat")

    def matches(self, provider_call_id: str, auth_id: str) -> bool:
        """Bind a signed start event to the expected call and wire format."""
        # Legacy streams carry an internal numeric account ID. In that case the
        # V3 signature already verified on the socket establishes the account.
        account_matches = self.account_id == auth_id or (
            self.account_id.isascii() and self.account_id.isdecimal()
        )
        return (
            account_matches
            and str(self.call_id) == provider_call_id
            and self.media_format.sample_rate == MEDIA_SAMPLE_RATE
        )


class StartEvent(BaseModel):
    event: Literal["start"]
    start: StreamStart


async def signed_fields(request: Request, settings: Settings) -> dict[str, str]:
    """Read a bounded Plivo form and reject it unless its signature matches."""
    if settings.mode != "live" or request.url.query:
        raise HTTPException(403, "Plivo callbacks are unavailable.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "Callback too large.")
        data.extend(chunk)
    try:
        pairs = parse_qsl(data.decode(), keep_blank_values=True, max_num_fields=64)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid callback.") from None
    fields = dict(pairs)
    if len(fields) != len(pairs) or not is_signed(
        settings,
        request.headers,
        "POST",
        request.url.path,
        fields,
    ):
        raise HTTPException(403, "Invalid Plivo callback signature.")
    return fields


async def callback(
    request: Request,
    settings: Settings,
    *,
    direction: Literal["inbound", "outbound"] = "outbound",
) -> Callback:
    """Validate the call fields of a signed Plivo request."""
    fields = await signed_fields(request, settings)
    try:
        event = Callback.model_validate(fields)
    except ValidationError:
        raise HTTPException(400, "Invalid callback fields.") from None
    if event.direction != direction:
        raise HTTPException(400, "Unexpected Plivo call direction.")
    return event


def destination_matches(value: str, expected: str) -> bool:
    """Plivo may send the country code with or without a leading plus."""
    try:
        return india_phone(f"+{value.lstrip('+')}", live=True) == expected
    except ValueError:
        return False


def routes(settings: Settings, calls: CallService) -> APIRouter:
    """Build carrier routes with explicit service instances."""
    router = APIRouter(prefix="/plivo")

    @router.post("/inbound")
    async def inbound(request: Request) -> Response:
        incoming = await callback(request, settings, direction="inbound")
        number = india_phone(settings.plivo_from_number, live=True)
        if not destination_matches(incoming.to, number):
            raise HTTPException(404, "Inbound number unavailable.")
        if incoming.status != "ringing":
            return Response(status_code=204)
        return Response(inbound_greeting_xml(), media_type="application/xml")

    @router.post("/answer/{attempt_id}")
    async def answer(attempt_id: UUID, request: Request) -> Response:
        incoming = await callback(request, settings)
        attempt = await calls.attempts.get(attempt_id)
        if not attempt or not destination_matches(incoming.to, attempt.to_phone_e164):
            raise HTTPException(404, "Outbound attempt unavailable.")
        if not await calls.attempts.bind(attempt, str(incoming.call_id), answered=True):
            return Response("<Response><Hangup /></Response>", media_type="application/xml")
        return Response(answer_xml(settings, attempt.id), media_type="application/xml")

    @router.post("/status/{attempt_id}", status_code=204)
    async def status(attempt_id: UUID, request: Request) -> Response:
        incoming = await callback(request, settings)
        attempt = await calls.attempts.get(attempt_id)
        if not attempt or not destination_matches(incoming.to, attempt.to_phone_e164):
            raise HTTPException(404, "Outbound attempt unavailable.")
        call_id = str(incoming.call_id)
        if attempt.provider_call_id not in {None, call_id}:
            raise HTTPException(403, "Plivo call does not match the outbound attempt.")
        if attempt.status in TERMINAL_STATUSES:
            return Response(status_code=204)
        if (
            await calls.attempts.bind(attempt, call_id, answered=False)
            and incoming.status in TERMINAL_CARRIER_STATES
        ):
            refreshed = await calls.attempts.get(attempt_id)
            if refreshed:
                await calls.terminal(refreshed, incoming.status)
        return Response(status_code=204)

    @router.post("/machine/{attempt_id}", status_code=204)
    async def machine(attempt_id: UUID, request: Request, background: BackgroundTasks) -> None:
        fields = await signed_fields(request, settings)
        try:
            detection = MachineDetection.model_validate(fields)
        except ValidationError:
            raise HTTPException(400, "Invalid machine detection fields.") from None
        attempt = await calls.attempts.get(attempt_id)
        if not attempt or attempt.provider_call_id != str(detection.call_id):
            raise HTTPException(404, "Outbound attempt unavailable.")
        if detection.machine and attempt.status not in TERMINAL_STATUSES:
            logger.info("plivo_machine_detected", extra={"attempt_id": str(attempt_id)})
            background.add_task(calls.voicemail, attempt)

    @router.websocket("/stream/{attempt_id}")
    async def stream(websocket: WebSocket, attempt_id: UUID) -> None:
        if (
            settings.mode != "live"
            or websocket.url.query
            or not is_signed(settings, websocket.headers, "GET", websocket.url.path)
        ):
            logger.info(
                "plivo_stream_rejected",
                extra={"attempt_id": str(attempt_id), "error": "invalid_upgrade"},
            )
            await websocket.close(code=1008)
            return
        attempt = await calls.attempts.get(attempt_id)
        if not attempt or attempt.status != "active" or not attempt.provider_call_id:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        try:
            raw = await asyncio.wait_for(websocket.receive_text(), START_TIMEOUT_SECONDS)
            if len(raw) > MAX_WEBHOOK_BYTES:
                await websocket.close(code=1009)
                return
            start = StartEvent.model_validate_json(raw).start
            if not start.matches(attempt.provider_call_id, settings.plivo_auth_id):
                logger.warning(
                    "plivo_stream_rejected",
                    extra={"attempt_id": str(attempt_id), "error": "start_binding_mismatch"},
                )
                await websocket.close(code=1008)
                return
        except WebSocketDisconnect:
            return
        except (ValidationError, TimeoutError) as error:
            logger.warning(
                "plivo_stream_rejected",
                extra={"attempt_id": str(attempt_id), "error": type(error).__name__},
            )
            await websocket.close(code=1008)
            return
        logger.info(
            "plivo_stream_started",
            extra={"attempt_id": str(attempt_id), "stream_id": str(start.stream_id)},
        )
        try:
            await calls.stream(websocket, attempt, str(start.stream_id))
        except WebSocketDisconnect:
            logger.info("plivo_stream_ended", extra={"attempt_id": str(attempt_id)})
        except Exception as error:
            logger.error(
                "plivo_stream_failed",
                extra={"attempt_id": str(attempt_id), "error": type(error).__name__},
            )
        finally:
            with suppress(WebSocketDisconnect, RuntimeError):
                await websocket.close()

    return router
