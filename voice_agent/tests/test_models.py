"""Verify the model settings endpoints without calling a live provider."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from voice_agent.adapters.database import Database
from voice_agent.adapters.sarvam import Sarvam
from voice_agent.adapters.voice_settings import StoredVoiceSettings, VoiceModels, VoiceSettings
from voice_agent.api.models import routes
from voice_agent.core.config import Settings
from voice_agent.main import create_app
from voice_agent.modules.screening.contracts import ProposedGrades
from voice_agent.modules.screening.worker import Worker


def test_catalogue_filters_pipeline_choices_and_accepts_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = SecretStr(uuid4().hex)
    key = SecretStr("simulated-provider-api-key")
    settings = Settings(mode="fake", internal_token=token, sarvam_api_key=key)
    settings_written: list[VoiceModels] = []

    async def read(_store: VoiceSettings) -> StoredVoiceSettings:
        return StoredVoiceSettings()

    async def save_models(_store: VoiceSettings, models: VoiceModels) -> None:
        settings_written.append(models)

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/models"
        assert request.headers["api-subscription-key"] == key.get_secret_value()
        return httpx.Response(
            200,
            json={
                "data": [{"id": "gemma4"}, {"id": "unwired-model"}, {"id": "sarvam-105b"}],
            },
        )

    monkeypatch.setattr(VoiceSettings, "read", read)
    monkeypatch.setattr(VoiceSettings, "save_models", save_models)
    app = FastAPI()
    http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    app.include_router(routes(settings, VoiceSettings(Database(""), settings), http))
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"}
    with TestClient(app) as client:
        assert client.get("/internal/sarvam/models").status_code == 401
        catalogue = client.get("/internal/sarvam/models", headers=headers).json()
        assert "unwired-model" in {entry["id"] for entry in catalogue["llms"]}
        assert "unwired-model" not in catalogue["rp"]
        assert "saaras:v4" in catalogue["stt"]
        assert "bulbul:v3" in catalogue["tts"]
        defaults = client.get("/internal/models", headers=headers).json()
        assert defaults == VoiceModels().model_dump()
        changed = {**defaults, "frp": "gemma4", "tts": "bulbul:v3", "voice": "shubh"}
        assert client.put("/internal/models", headers=headers, json=changed).json() == changed
        assert settings_written == [VoiceModels.model_validate(changed)]


def test_credential_validation_does_not_echo_the_submitted_key() -> None:
    token = SecretStr(uuid4().hex)
    app = create_app(
        Settings(
            mode="fake",
            internal_token=token,
            database_url=SecretStr("postgresql://frontdesk_voice@127.0.0.1/frontdesk_voice_dev"),
        )
    )
    response = TestClient(app).put(
        "/internal/sarvam/credential",
        headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        json={"api_key": "sensitive"},
    )
    assert response.status_code == 422
    assert "sensitive" not in response.text


def test_default_live_backend_serves_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Database, "ready", AsyncMock(return_value=True))
    monkeypatch.setattr(Worker, "run", AsyncMock())
    app = create_app(
        Settings(
            mode="live",
            public_origin="https://voice.example.com",
            plivo_auth_id="test-account",
            plivo_auth_token=SecretStr("test-token"),
            plivo_from_number="+912226500000",
            test_numbers="+919876543210",
            database_url=SecretStr("postgresql://frontdesk_voice@127.0.0.1/frontdesk_voice_dev"),
        )
    )

    with TestClient(app) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "pipeline": "pipecat_flows"}


def test_production_refuses_fake_calls() -> None:
    with pytest.raises(ValueError, match="Fake calls are forbidden"):
        Settings(_env_file=None, environment="production", mode="fake")
    assert Settings(_env_file=None, environment="development", mode="fake").mode == "fake"


def test_model_voice_lists_use_provider_specific_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    token = SecretStr(uuid4().hex)
    settings = Settings(
        mode="fake",
        internal_token=token,
        sarvam_api_key=SecretStr("fake-sarvam-token"),
        openai_api_key=SecretStr("fake-openai-token"),
        cartesia_api_key=SecretStr("fake-cartesia-token"),
    )
    saved_models: list[VoiceModels] = []

    async def read(_store: VoiceSettings) -> StoredVoiceSettings:
        return StoredVoiceSettings()

    async def save_choice(_store: VoiceSettings, models: VoiceModels) -> None:
        saved_models.append(models)

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.openai.com":
            assert request.headers["authorization"] == "Bearer fake-openai-token"
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "gpt-6-luna"}]})
            assert request.url.path == "/v1/models/gpt-4o-mini-tts"
            return httpx.Response(200, json={"id": "gpt-4o-mini-tts"})
        if request.url.host == "api.cartesia.ai":
            assert request.headers["cartesia-version"] == "2026-03-01"
            assert request.headers["authorization"] == "Bearer fake-cartesia-token"
            assert request.url.params.get("starting_after") in {None, "prior"}
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "voice_abc", "name": "Preview Voice", "language": "hi"}],
                    "has_more": True,
                },
            )
        assert request.headers["api-subscription-key"] == "fake-sarvam-token"
        return httpx.Response(200, json={"data": [{"id": "sarvam-105b"}]})

    monkeypatch.setattr(VoiceSettings, "read", read)
    monkeypatch.setattr(VoiceSettings, "save_models", save_choice)
    http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    app = FastAPI()
    app.include_router(routes(settings, VoiceSettings(Database(""), settings), http))
    headers = {"Authorization": f"Bearer {token.get_secret_value()}"}
    with TestClient(app) as client:
        v4 = client.get("/internal/tts/sarvam/voices?model=bulbul:v4-flash", headers=headers).json()
        assert len(v4["voices"]) >= 200
        assert "shubh_enhi_ads" in {voice["id"] for voice in v4["voices"]}
        v3 = client.get("/internal/tts/sarvam/voices?model=bulbul:v3", headers=headers).json()
        assert "shubh" in {voice["id"] for voice in v3["voices"]}
        ai = client.get("/internal/tts/openai/voices?model=gpt-4o-mini-tts", headers=headers).json()
        assert "marin" in {voice["id"] for voice in ai["voices"]}
        sonic = client.get(
            "/internal/tts/cartesia/voices?model=sonic-3.6&cursor=prior", headers=headers
        ).json()
        assert sonic["next_cursor"] == "voice_abc"
        assert sonic["voices"][0]["language"] == "hi"
        options = client.get("/internal/providers/openai/models", headers=headers).json()
        assert options["stages"]["rp"] == ["gpt-6-luna"]
        assert options["stages"]["frp"] == ["gpt-6-luna"]
        choices = VoiceModels(
            rp_provider="openai", rp="gpt-6-luna", stt_provider="cartesia", stt="ink-2"
        )
        assert choices.tts_provider == "sarvam"
        response = client.put("/internal/models", headers=headers, json=choices.model_dump())
        assert response.status_code == 200
        assert saved_models == [choices]


async def test_sarvam_grade_respects_configured_reasoning() -> None:
    requests = []

    def provider(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"grades":[]}'}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        client = Sarvam("fake-sarvam-token", http)
        await client.generate("sarvam-105b", "Draft short phrases", {}, ProposedGrades)
        await client.propose("sarvam-105b", "Grade the evidence", {}, reasoning="medium")
    assert "reasoning_effort" not in requests[0]
    assert requests[1]["reasoning_effort"] == "medium"
