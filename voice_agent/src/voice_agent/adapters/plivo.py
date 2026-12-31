"""Plivo REST calls, callback verification and media stream instructions."""

from collections.abc import Mapping
from importlib import import_module
from typing import Protocol, cast
from uuid import UUID
from xml.etree.ElementTree import Element, SubElement, tostring

import httpx
from pydantic import BaseModel, Field

from voice_agent.core.config import (
    FINAL_ANSWER_GRACE_SECONDS,
    OPENING_ALLOWANCE_SECONDS,
    Settings,
    india_phone,
)

MEDIA_CONTENT_TYPE = "audio/x-mulaw;rate=8000"
MEDIA_SAMPLE_RATE = 8000
TERMINAL_CARRIER_STATES = frozenset(
    {
        "completed",
        "hangup",
        "failed",
        "no-answer",
        "no_answer",
        "busy",
        "cancel",
        "cancelled",
        "canceled",
        "timeout",
        "voicemail",
        "machine",
    }
)
HANGUP_STATES = {
    "busy line": "busy",
    "busy everywhere": "busy",
    "no answer": "no-answer",
    "ring timeout reached": "no-answer",
    "machine detected": "voicemail",
}
HANGUP_GRACE_SECONDS = 15


class SignatureValidator(Protocol):
    """Typed boundary for the Plivo SDK signature utility."""

    def __call__(
        self,
        method: str,
        uri: str,
        nonce: str,
        auth_token: str,
        v3_signature: str,
        params: dict[str, str] | None = None,
    ) -> bool: ...


validate_v3 = cast(
    SignatureValidator,
    import_module("plivo.utils.signature_v3").validate_v3_signature,
)


class DialRejected(Exception):
    """Plivo declined the request before it could start a call."""


class DialRetryable(Exception):
    """Plivo was rate limited or unavailable; the same attempt can be dialed again."""


class DialResponse(BaseModel):
    """Relevant result of provisioning a call."""

    request_uuid: str = Field(min_length=1, max_length=128)


class Plivo:
    """Create and manage outbound Plivo calls with bounded HTTP requests."""

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient,
        *,
        total_call_seconds: int | None = None,
    ) -> None:
        if settings.plivo_auth_token is None:
            raise ValueError("Plivo credentials are required.")
        self.settings = settings
        self.client = client
        self.total_call_seconds = total_call_seconds
        self.auth = httpx.BasicAuth(
            settings.plivo_auth_id,
            settings.plivo_auth_token.get_secret_value(),
        )
        self.base_url = f"https://api.plivo.com/v1/Account/{settings.plivo_auth_id}/Call/"

    async def dial(self, attempt_id: UUID, destination: str, duration_seconds: int) -> str:
        """Return the carrier request ID; only rate limits and server errors can be retried."""
        origin = self.settings.public_origin
        call_budget = self.total_call_seconds
        if call_budget is None:
            call_budget = OPENING_ALLOWANCE_SECONDS + duration_seconds + FINAL_ANSWER_GRACE_SECONDS
        carrier_limit = call_budget + HANGUP_GRACE_SECONDS
        response = await self.client.post(
            self.base_url,
            auth=self.auth,
            json={
                "from": india_phone(self.settings.plivo_from_number, live=True),
                "to": destination,
                "answer_url": f"{origin}/plivo/answer/{attempt_id}",
                "answer_method": "POST",
                "ring_url": f"{origin}/plivo/status/{attempt_id}",
                "ring_method": "POST",
                "hangup_url": f"{origin}/plivo/status/{attempt_id}",
                "hangup_method": "POST",
                "time_limit": carrier_limit,
                "machine_detection": "true",
                "machine_detection_url": f"{origin}/plivo/machine/{attempt_id}",
                "machine_detection_method": "POST",
            },
        )
        if response.status_code == httpx.codes.TOO_MANY_REQUESTS or response.is_server_error:
            raise DialRetryable(f"Plivo could not take the call with HTTP {response.status_code}.")
        if response.is_client_error:
            raise DialRejected(f"Plivo rejected the call with HTTP {response.status_code}.")
        response.raise_for_status()
        return DialResponse.model_validate_json(response.content).request_uuid

    async def status(self, call_id: str) -> str | None:
        """Use a completed call record when available, otherwise check for live media."""
        url = f"{self.base_url}{call_id}/"
        response = await self.client.get(url, auth=self.auth)
        if response.status_code != 404:
            response.raise_for_status()
            body = response.json()
            if isinstance(body, dict):
                return HANGUP_STATES.get(
                    str(body.get("hangup_cause_name", "")).casefold(), "completed"
                )
            return None
        response = await self.client.get(url, auth=self.auth, params={"status": "live"})
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return "active"

    async def hangup(self, call_id: str) -> None:
        """End a call after its goodbye has played or the playback timeout expires."""
        response = await self.client.delete(f"{self.base_url}{call_id}/", auth=self.auth)
        if response.status_code != 404:
            response.raise_for_status()

    async def call_record(self, call_id: str) -> dict[str, object] | None:
        """Fetch billable carrier fields once a completed call record is available."""
        response = await self.client.get(f"{self.base_url}{call_id}/", auth=self.auth, timeout=4)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        fields = {
            "call_uuid",
            "call_duration",
            "ring_duration",
            "billed_duration",
            "total_amount",
            "total_rate",
            "currency",
            "hangup_cause_name",
            "hangup_source",
            "answer_time",
            "end_time",
        }
        body = response.json()
        if not isinstance(body, dict):
            return None
        result = {key: value for key, value in body.items() if key in fields}
        stream = await self.client.get(
            f"{self.base_url}{call_id}/Stream/", auth=self.auth, timeout=4
        )
        if stream.is_success:
            payload = stream.json()
            if isinstance(payload, dict) and isinstance(rows := payload.get("objects"), list):
                stream_fields = {
                    "stream_id",
                    "bill_duration",
                    "billed_amount",
                    "start_time",
                    "end_time",
                }
                result["streams"] = [
                    {k: v for k, v in row.items() if k in stream_fields}
                    for row in rows
                    if isinstance(row, dict)
                ]
        return result


def is_signed(
    settings: Settings,
    headers: Mapping[str, str],
    method: str,
    path: str,
    params: dict[str, str] | None = None,
) -> bool:
    """Verify the public URL used by Plivo, independent of proxy headers."""
    credential = settings.plivo_auth_token
    nonce = headers.get("x-plivo-signature-v3-nonce", "")
    signature = headers.get("x-plivo-signature-v3", "")
    if credential is None or not nonce or not signature or len(nonce) > 128:
        return False
    if len(signature) > 512:
        return False
    origin = (
        settings.public_origin.replace("https://", "wss://", 1)
        if method == "GET"
        else (settings.public_origin)
    )
    return validate_v3(
        method, f"{origin}{path}", nonce, credential.get_secret_value(), signature, params
    )


def answer_xml(settings: Settings, attempt_id: UUID) -> str:
    """Return stream instructions bound to exactly one outbound attempt."""
    root = Element("Response")
    stream = SubElement(
        root,
        "Stream",
        {
            "bidirectional": "true",
            "keepCallAlive": "true",
            "contentType": MEDIA_CONTENT_TYPE,
        },
    )
    stream.text = (
        f"{settings.public_origin.replace('https://', 'wss://', 1)}/plivo/stream/{attempt_id}"
    )
    SubElement(root, "Hangup")
    return tostring(root, encoding="unicode")


def inbound_greeting_xml() -> str:
    """Play the callback notice in early media, then reject the unanswered call."""
    root = Element("Response")
    early_media = SubElement(root, "PreAnswer")
    SubElement(early_media, "Wait", {"length": "1"})
    speech = SubElement(early_media, "Speak", {"voice": "Polly.Raveena", "language": "en-IN"})
    prosody = SubElement(speech, "prosody", {"rate": "75%"})
    prosody.text = (
        "Welcome to FrontDesk. "
        "For screening questions or rescheduling, please reply to your interview email. Thank you."
    )
    SubElement(root, "Hangup", {"reason": "rejected"})
    return tostring(root, encoding="unicode")
