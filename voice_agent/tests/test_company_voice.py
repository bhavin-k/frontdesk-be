"""Company voice choices, encrypted provider keys and the fallback used when a key breaks."""

import base64
import io
import json
import wave
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from ats_calls import Booking, accepted, ats_booking, live_settings, run
from conftest import SharedDatabase
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import SecretStr
from test_dialing import dial_job

from voice_agent.adapters import company_voice
from voice_agent.adapters.company_voice import CompanyVoice, TooManySamples, VoiceChoice
from voice_agent.adapters.voice_catalogue import DEFAULT_VOICE, RECOMMENDED, is_male, sarvam_voices
from voice_agent.adapters.voice_settings import VoiceSettings
from voice_agent.core.config import Settings
from voice_agent.main import create_app
from voice_agent.modules.screening.contracts import FrozenConfig

KEY = SecretStr("company-provider-key-4f2a")
ENCRYPTION_KEY = SecretStr(Fernet.generate_key().decode())
ALL_PROVIDERS = "sarvam,openai,cartesia"


def speech(pcm: bytes = b"\0\0" * 800) -> dict[str, list[str]]:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(pcm)
    return {"audios": [base64.b64encode(output.getvalue()).decode()]}


class Provider:
    """Answer speech requests and remember the key and voice each one used."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.failure: httpx.Response | Exception | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        key = request.headers.get("api-subscription-key") or request.headers["authorization"]
        self.calls.append((key.removeprefix("Bearer "), body.get("speaker") or body.get("voice")))
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure is not None:
            return self.failure
        if request.url.host == "api.openai.com":
            return httpx.Response(200, content=b"\0\0" * 2400)
        return httpx.Response(200, json=speech())


def company(booking: Booking, provider: Callable[..., Any], **overrides: Any) -> CompanyVoice:
    settings = live_settings(
        **{"credential_key": ENCRYPTION_KEY, "voice_providers": ALL_PROVIDERS, **overrides}
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    return CompanyVoice(booking.db, settings, client, VoiceSettings(booking.db, settings))


def frozen(**overrides: Any) -> FrozenConfig:
    return FrozenConfig.model_validate(
        {
            "candidate_name": "Asha",
            "company": "Example",
            "role_title": "Engineer",
            "jd_summary": "Build",
            "resume_summary": "Built",
            "company_facts": [],
            "recruiter_instructions": "",
            "voice": "nova",
            "tts_provider": "openai",
            "duration_seconds": 600,
            "prompt_versions": {},
            "models": {"tts": "gpt-4o-mini-tts", "stt": "saaras:v4"},
            **overrides,
        }
    )


def test_catalogue_offers_labelled_voices_that_suit_a_call() -> None:
    voices = {voice.id: voice for voice in sarvam_voices()}
    assert [voice.id for voice in sarvam_voices()][: len(RECOMMENDED)] == list(RECOMMENDED)
    assert voices[DEFAULT_VOICE].gender == "female"
    assert voices["sunny_enhi_customer"].gender == "male"
    assert voices["dev_en_conversational"].gender is None
    assert voices["simran_en_sales"].languages == ["en-IN"]
    assert voices["simran_enhi_customer"].languages == ["en-IN", "hi-IN"]
    assert voices["kabir"].model == "bulbul:v3" and voices["kabir"].gender == "male"
    assert voices["priya"].gender == "female"
    assert (is_male("kabir"), is_male("priya"), is_male("nova")) == (True, False, False)
    for unsuitable in ("nupur_en_kids", "girish_en_devotional", "aparna_hi_customer"):
        assert unsuitable not in voices


@pytest.mark.integration
def test_choice_is_saved_per_company_and_follows_the_language_rule(
    shared_database: SharedDatabase,
) -> None:
    async def scenario() -> None:
        booking, other = await ats_booking(shared_database), await ats_booking(shared_database)
        voices = company(booking, Provider())
        assert (await voices.state(booking.tenant)).voice == DEFAULT_VOICE
        both = ["hi-IN", "en-IN"]
        with pytest.raises(ValueError, match="English only"):
            await voices.save(
                booking.tenant,
                VoiceChoice(provider="sarvam", voice="simran_en_sales", languages=both),
            )
        for voice, languages in (("simran_enhi_customer", ["hi-IN"]), ("unknown", ["en-IN"])):
            with pytest.raises(ValueError):
                await voices.save(
                    booking.tenant,
                    VoiceChoice(provider="sarvam", voice=voice, languages=languages),
                )
        await voices.save(
            booking.tenant,
            VoiceChoice(provider="sarvam", voice="simran_enhi_customer", languages=both),
        )
        saved = await voices.state(booking.tenant)
        assert (saved.voice_name, saved.languages) == ("Simran", ["en-IN", "hi-IN"])
        assert (await voices.state(other.tenant)).voice == DEFAULT_VOICE

        v3 = {"provider": "sarvam", "voice": "kabir", "languages": ["en-IN"]}
        for untested in ({"thinking_model": "glm5.3"}, {"listening_model": "unknown"}):
            with pytest.raises(ValueError, match="model from the list"):
                await voices.save(booking.tenant, VoiceChoice.model_validate(v3 | untested))
        chosen = {"listening_model": "saaras:v3-realtime", "thinking_model": "gemma4"}
        await voices.save(booking.tenant, VoiceChoice.model_validate(v3 | chosen))
        state = await voices.state(booking.tenant)
        assert (state.listening_model, state.thinking_model) == ("saaras:v3-realtime", "gemma4")
        [row] = await booking.rows(
            "SELECT model FROM voice_preferences WHERE tenant_id=%s", booking.tenant
        )
        assert row["model"] == "bulbul:v3"

    run(scenario())


@pytest.mark.integration
def test_key_is_checked_encrypted_and_never_returned(shared_database: SharedDatabase) -> None:
    async def scenario() -> None:
        booking, provider = await ats_booking(shared_database), Provider()
        voices = company(booking, provider)
        provider.failure = httpx.Response(401, json={"error": "bad key"})
        with pytest.raises(httpx.HTTPStatusError):
            await voices.save_key(booking.tenant, "openai", KEY)
        query = "SELECT * FROM voice_credentials WHERE tenant_id=%s"
        assert await booking.rows(query, booking.tenant) == []

        provider.failure = None
        await voices.save_key(booking.tenant, "openai", KEY)
        [row] = await booking.rows(query, booking.tenant)
        assert KEY.get_secret_value() not in json.dumps(row, default=str)
        assert await voices.own_key(booking.tenant, "openai") == KEY
        state = await voices.state(booking.tenant)
        assert KEY.get_secret_value() not in state.model_dump_json()
        [openai] = [item for item in state.providers if item.provider == "openai"]
        assert (openai.status, openai.last_four) == ("connected", "4f2a")

        await voices.save(
            booking.tenant,
            VoiceChoice(
                provider="openai", voice="nova", languages=["en-IN"], thinking_model="gemma4"
            ),
        )
        await voices.delete_key(booking.tenant, "openai")
        state = await voices.state(booking.tenant)
        assert (state.voice, state.thinking_model) == (DEFAULT_VOICE, "gemma4")

    run(scenario())


@pytest.mark.integration
def test_keys_need_an_encryption_key_and_an_offered_provider(
    shared_database: SharedDatabase,
) -> None:
    async def scenario() -> None:
        booking = await ats_booking(shared_database)
        without = company(booking, Provider(), credential_key=None)
        assert not (await without.state(booking.tenant)).can_store_keys
        with pytest.raises(ValueError, match="CREDENTIAL_KEY"):
            await without.save_key(booking.tenant, "openai", KEY)
        closed = company(booking, Provider(), voice_providers="sarvam")
        statuses = [item.status for item in (await closed.state(booking.tenant)).providers]
        assert statuses == ["included", "coming_soon", "coming_soon"]
        with pytest.raises(ValueError, match="not available yet"):
            await closed.save_key(booking.tenant, "openai", KEY)

    run(scenario())


@pytest.mark.integration
def test_refused_key_falls_back_and_alerts_hr_once(shared_database: SharedDatabase) -> None:
    async def scenario() -> None:
        booking, provider = await ats_booking(shared_database), Provider()
        voices, config = company(booking, provider), frozen()
        await voices.save_key(booking.tenant, "openai", KEY)
        assert await voices.for_call(booking.tenant, config) == (config, KEY)

        for outage in (
            httpx.Response(503),
            httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}),
            httpx.ConnectTimeout("slow"),
        ):
            provider.failure = outage
            await voices.check_before_call(booking.tenant, config)
        assert await voices.for_call(booking.tenant, config) == (config, KEY)
        assert (await booking.state())["alerts"] == []

        provider.failure = httpx.Response(429, json={"error": {"code": "insufficient_quota"}})
        await voices.check_before_call(booking.tenant, config)
        await voices.check_before_call(booking.tenant, config)
        fallback, key = await voices.for_call(booking.tenant, config)
        assert (fallback.tts_provider, fallback.voice) == ("sarvam", DEFAULT_VOICE)
        assert fallback.models == {"tts": "bulbul:v4-flash", "stt": "saaras:v4"}
        assert key and key.get_secret_value() == "fixture-sarvam-key"
        alerts = await booking.rows(
            "SELECT label,voice_provider FROM hr_alerts WHERE tenant_id=%s", booking.tenant
        )
        assert [alert["voice_provider"] for alert in alerts] == ["openai"]
        assert alerts[0]["label"].startswith("Your OpenAI key stopped working")

    run(scenario())


@pytest.mark.integration
def test_refused_company_key_does_not_stop_the_dial(shared_database: SharedDatabase) -> None:
    async def scenario() -> None:
        booking, provider = await ats_booking(shared_database), Provider()
        voices = company(booking, provider)
        await voices.save_key(booking.tenant, "sarvam", KEY)
        provider.failure = httpx.Response(403)
        calls = booking.calls(live_settings(), accepted)
        calls.company_voice = voices
        assert await calls.dial(dial_job(booking), booking.attempt)
        state = await booking.state()
        assert state["attempts"] == [("dial_unknown", None)]
        assert len(state["alerts"]) == 1

    run(scenario())


@pytest.mark.integration
def test_lost_encryption_key_still_places_the_call(shared_database: SharedDatabase) -> None:
    async def scenario() -> None:
        booking = await ats_booking(shared_database)
        await company(booking, Provider()).save_key(booking.tenant, "sarvam", KEY)
        rotated = company(
            booking, Provider(), credential_key=SecretStr(Fernet.generate_key().decode())
        )
        config = frozen(
            tts_provider="sarvam", voice="sunny_enhi_customer", models={"tts": "bulbul:v4-flash"}
        )
        await rotated.check_before_call(booking.tenant, config)
        used, key = await rotated.for_call(booking.tenant, config)
        assert used == config and key and key.get_secret_value() == "fixture-sarvam-key"
        assert len((await booking.state())["alerts"]) == 1

    run(scenario())


@pytest.mark.integration
def test_samples_are_made_once_and_limited(
    shared_database: SharedDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        booking, provider = await ats_booking(shared_database), Provider()
        voices = company(booking, provider)
        first = await voices.sample(booking.tenant, "sarvam", DEFAULT_VOICE, "en-IN")
        assert first == await voices.sample(booking.tenant, "sarvam", DEFAULT_VOICE, "en-IN")
        assert provider.calls == [("fixture-sarvam-key", DEFAULT_VOICE)]
        with wave.open(io.BytesIO(first)) as audio:
            assert audio.getframerate() == 8000
        with pytest.raises(ValueError):
            await voices.sample(booking.tenant, "sarvam", "simran_en_sales", "hi-IN")
        monkeypatch.setattr(company_voice, "SAMPLES_PER_MINUTE", 1)
        with pytest.raises(TooManySamples):
            await voices.sample(booking.tenant, "sarvam", DEFAULT_VOICE, "hi-IN")

    run(scenario())


def test_internal_routes_need_the_token_and_hide_a_submitted_key() -> None:
    token = SecretStr(uuid4().hex)
    app = create_app(
        Settings(
            _env_file=None,
            mode="fake",
            internal_token=token,
            database_url=SecretStr("postgresql://frontdesk_voice@127.0.0.1/frontdesk_voice_dev"),
        )
    )
    path = f"/internal/tenants/{UUID(int=1)}/voice"
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"}
    client = TestClient(app)
    assert client.get(path).status_code == 401
    voices = client.get(f"{path}/sarvam/voices", headers=headers).json()
    assert voices[0]["id"] == DEFAULT_VOICE
    refused = client.put(f"{path}/openai/key", headers=headers, json={"api_key": "sensitive"})
    assert refused.status_code == 422
    assert "sensitive" not in refused.text
