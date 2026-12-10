"""Exercise the bearer-protected call submission boundary without dialing."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from voice_agent.adapters.attempts import Attempts
from voice_agent.adapters.database import Database
from voice_agent.api.calls import routes
from voice_agent.core.config import Settings
from voice_agent.modules.screening.worker import Worker
from voice_agent.modules.screening_flows.server import create_flows_app


def test_call_submission_requires_token_and_only_queues_valid_bookings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "test-internal-call-token-with-32-characters"
    attempt_id = uuid4()
    queued: list[tuple[UUID, UUID]] = []

    async def queue(_attempts: Attempts, screening_id: UUID, booking_id: UUID) -> UUID:
        queued.append((screening_id, booking_id))
        return attempt_id

    monkeypatch.setattr(Attempts, "queue", queue)
    app = FastAPI()
    settings = Settings(mode="fake", internal_token=SecretStr(token))
    database = Database("")
    app.include_router(routes(settings, Attempts(database)))
    screening, booking = uuid4(), uuid4()
    payload = {"screening_id": str(screening), "booking_id": str(booking)}
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        assert client.post("/internal/calls", json=payload).status_code == 401
        assert client.post("/internal/calls", json={}, headers=headers).status_code == 422
        assert queued == []
        response = client.post("/internal/calls", json=payload, headers=headers)
    assert response.status_code == 202
    assert response.json() == {"attempt_id": str(attempt_id)}
    assert queued == [(screening, booking)]


def test_flows_http_adds_request_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    async def idle(_worker: Worker, _types: tuple[str, ...]) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(Database, "ready", AsyncMock(return_value=True))
    monkeypatch.setattr(Worker, "run", idle)
    settings = Settings(
        _env_file=None,
        mode="fake",
        database_url=SecretStr("postgresql://frontdesk_voice@127.0.0.1/frontdesk_voice_test"),
    )
    with TestClient(create_flows_app(settings)) as client:
        response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "pipeline": "pipecat_flows"}
    assert UUID(response.headers["X-Request-ID"])
    assert response.headers["X-Content-Type-Options"] == "nosniff"
