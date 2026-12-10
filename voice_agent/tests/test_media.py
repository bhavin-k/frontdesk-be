"""Exercise carrier authentication, playback ordering, and acknowledgement timing."""

import asyncio
import json
from base64 import b64encode
from hashlib import sha256
from hmac import digest
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4
from xml.etree.ElementTree import fromstring

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from voice_agent.adapters.plivo import HANGUP_GRACE_SECONDS, Plivo, is_signed
from voice_agent.api.plivo import StartEvent, routes
from voice_agent.core.config import MAX_CALL_SECONDS, Settings
from voice_agent.modules.screening.acknowledgement import (
    Phrase,
    PhraseDraft,
    load_bundle,
    publish,
    with_acknowledgement,
)
from voice_agent.modules.screening.call_service import CallService
from voice_agent.modules.screening.media import PlivoMedia


async def test_plivo_total_call_limit_does_not_use_the_interview_duration() -> None:
    settings = Settings(
        mode="fake",
        public_origin="https://voice.example.com",
        plivo_auth_token=SecretStr("test-token"),
        plivo_from_number="+912226500000",
    )

    async def capture(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["time_limit"] == MAX_CALL_SECONDS + HANGUP_GRACE_SECONDS
        return httpx.Response(201, json={"request_uuid": "test-dial"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
        plivo = Plivo(settings, client, total_call_seconds=MAX_CALL_SECONDS)
        assert await plivo.dial(uuid4(), "+919876543210", duration_seconds=600) == "test-dial"


def test_plivo_websocket_signature_binds_public_path() -> None:
    settings = Settings(
        mode="fake",
        public_origin="https://voice.example.com",
        plivo_auth_token=SecretStr("test-token"),
    )
    path = "/plivo/stream/test"
    signed = digest(b"test-token", f"wss://voice.example.com{path}.22222".encode(), sha256)
    headers = {
        "x-plivo-signature-v3": b64encode(signed).decode(),
        "x-plivo-signature-v3-nonce": "22222",
    }
    assert is_signed(settings, headers, "GET", path)
    assert not is_signed(settings, headers, "GET", path + "-other")
    assert not is_signed(settings, {}, "GET", path)


def test_inbound_greeting_uses_signed_early_media_without_the_call_service() -> None:
    origin = "https://voice.example.com"
    path = "/plivo/inbound"
    number = "+912226500000"
    settings = Settings(
        mode="live",
        public_origin=origin,
        plivo_auth_id="test-account",
        plivo_auth_token=SecretStr("test-token"),
        plivo_from_number=number,
        test_numbers="+919876543210",
    )
    calls = Mock(spec=CallService)
    app = FastAPI()
    app.include_router(routes(settings, calls))
    form = {
        "CallUUID": str(uuid4()),
        "Direction": "inbound",
        "CallStatus": "ringing",
        "To": number.removeprefix("+"),
    }

    def sign_callback(fields: dict[str, str]) -> dict[str, str]:
        nonce = "22222"
        suffix = "".join(key + value for key, value in sorted(fields.items()))
        signature = digest(b"test-token", f"{origin}{path}?{suffix}.{nonce}".encode(), sha256)
        return {
            "x-plivo-signature-v3": b64encode(signature).decode(),
            "x-plivo-signature-v3-nonce": nonce,
        }

    with TestClient(app) as client:
        response = client.post(path, data=form, headers=sign_callback(form))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/xml")
        root = fromstring(response.text)
        assert [child.tag for child in root] == ["PreAnswer", "Hangup"]
        pause, speech = root[0]
        assert pause.tag == "Wait"
        assert pause.attrib == {"length": "1"}
        assert speech.tag == "Speak"
        assert speech.attrib == {"voice": "Polly.Raveena", "language": "en-IN"}
        prosody = speech.find("prosody")
        assert prosody is not None
        assert prosody.attrib == {"rate": "75%"}
        assert prosody.text == (
            "Welcome to FrontDesk. "
            "For screening questions or rescheduling, please reply to your interview email. "
            "Thank you."
        )
        assert root[1].attrib == {"reason": "rejected"}
        assert client.post(path, data=form).status_code == 403
        for overrides, expected in (
            ({"Direction": "outbound"}, 400),
            ({"CallStatus": "completed"}, 204),
            ({"To": "912226500001"}, 404),
        ):
            event = {**form, **overrides}
            assert (
                client.post(path, data=event, headers=sign_callback(event)).status_code == expected
            )
    assert calls.mock_calls == []


@pytest.mark.parametrize("numeric_account", ["155747", 155747])
def test_authenticated_stream_start_supports_numeric_account_id(
    numeric_account: str | int,
) -> None:
    call_id = str(uuid4())
    start = StartEvent.model_validate(
        {
            "event": "start",
            "start": {
                "callId": call_id,
                "streamId": str(uuid4()),
                "accountId": numeric_account,
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000},
            },
        }
    ).start
    assert start.matches(call_id, "MA-test-account")
    assert not start.matches(str(uuid4()), "MA-test-account")
    assert not start.model_copy(update={"account_id": "MA-other"}).matches(
        call_id,
        "MA-test-account",
    )


async def test_checkpoint_is_scoped_to_stream() -> None:
    media = PlivoMedia("stream-a")
    assert media.mark("first").message["event"] == "checkpoint"
    await media.deserialize(
        json.dumps({"event": "playedStream", "streamId": "stream-b", "name": "first"})
    )
    assert not await media.played("first", 0.01)
    media.mark("second")
    await media.deserialize(
        json.dumps({"event": "playedStream", "streamId": "stream-a", "name": "second"})
    )
    assert await media.played("second", 0.05)


async def test_fast_tool_avoids_ack_and_slow_tool_emits_once() -> None:
    seen: list[str] = []

    async def fast() -> str:
        return "saved"

    async def acknowledge() -> None:
        seen.append("ack")

    async def slow() -> str:
        await asyncio.sleep(0.03)
        return "saved"

    assert await with_acknowledgement(fast(), acknowledge, delay=0.01) == "saved"
    assert seen == []
    assert await with_acknowledgement(slow(), acknowledge, delay=0.01) == "saved"
    assert seen == ["ack"]


async def test_failed_refresh_keeps_previous_acknowledgements(tmp_path: Path) -> None:
    class FakeVoice:
        """Supply local PCM for a reviewed phrase."""

        async def synthesize(self, text: str, language: str, voice: str) -> bytes:
            if text == "Please wait":
                raise RuntimeError("provider unavailable")
            return b"\x00\x00" * 800

    voice = FakeVoice()
    draft = PhraseDraft(
        phrases=[
            Phrase(tool="save_screening_answer", language="en-IN", text="One moment"),
            Phrase(tool="save_screening_answer", language="hi-IN", text="एक पल"),
        ]
    )
    version = await publish(tmp_path, draft, "test-voice", voice)
    draft.phrases[0].text = "Please wait"
    with pytest.raises(RuntimeError, match="provider unavailable"):
        await publish(tmp_path, draft, "test-voice", voice)
    assert (tmp_path / "active").read_text(encoding="utf-8") == version
    bundle = load_bundle(tmp_path, version)
    assert bundle and bundle.clips[0].text == "One moment"
