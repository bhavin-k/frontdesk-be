"""Admins choose the call voice; bookings use it and provider keys stay out of reach."""

import os
from uuid import uuid4

import httpx
import psycopg
import pytest
from test_phase2_postgres import database as postgres_database
from test_phase2_postgres import missed_four_calls, tenant

from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.ats.services.desk import inbox
from recruitment.modules.company.models.access import allowed
from recruitment.modules.screening.schemas.voice_settings import VoiceChoice
from recruitment.modules.screening.services import voice_settings
from recruitment.modules.screening.services.booking import frozen_voice

database = postgres_database
pytestmark = pytest.mark.integration
SETTINGS = Settings.model_construct(
    voice_agent_url="http://voice-agent:8080",
    voice_agent_token=type("Token", (), {"get_secret_value": lambda self: "internal"})(),
)
KEY = "company-provider-key-4f2a"


def agent(monkeypatch, *responses):
    """Answer the voice agent's requests in order and return what it was sent."""
    sent, queue = [], list(responses)

    def request(method, url, **options):
        sent.append((method, url.partition("/internal")[2], options))
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(httpx, "request", request)
    return sent


def audits(database, owner):
    with database.transaction() as connection:
        return connection.execute(
            """SELECT event_type,after_data::text AS data FROM frontdesk.audit_events
               WHERE tenant_id=%s AND event_type LIKE 'voice.%%' ORDER BY occurred_at""",
            (owner.tenant_id,),
        ).fetchall()


def test_only_admins_may_change_voice_settings():
    for resource in ("voice-settings", "voice-settings/keys", "voice-settings/keys/openai"):
        for method in ("PATCH", "POST", "DELETE"):
            assert allowed("admin", method, resource)
            assert not allowed("recruiter", method, resource)
            assert not allowed("viewer", method, resource)
    assert allowed("viewer", "GET", "voice-settings")


def test_choice_reaches_the_agent_and_is_audited(database, monkeypatch):
    owner = tenant()
    choice = VoiceChoice(
        provider="sarvam",
        voice="sunny_enhi_customer",
        languages=["en-IN"],
        listening_model="saaras:v4",
        thinking_model="gemma4",
    )
    sent = agent(
        monkeypatch,
        httpx.Response(422, json={"detail": "Choose a voice from the list."}),
        httpx.Response(200, json={"voice": "sunny_enhi_customer"}),
        httpx.ConnectError("down"),
        httpx.Response(500, text="boom"),
    )
    with pytest.raises(AppError, match="Choose a voice from the list"):
        voice_settings.choose(database, SETTINGS, owner, choice)
    assert audits(database, owner) == []
    saved = voice_settings.choose(database, SETTINGS, owner, choice)
    assert saved["voice"] == choice.voice
    assert sent[1][2]["json"]["thinking_model"] == "gemma4"
    assert sent[1][:2] == ("PUT", f"/tenants/{owner.tenant_id}/voice")
    assert [row["event_type"] for row in audits(database, owner)] == ["voice.changed"]
    for _ in range(2):
        with pytest.raises(AppError) as unavailable:
            voice_settings.choose(database, SETTINGS, owner, choice)
        assert unavailable.value.status == 503


def test_new_key_clears_the_alert_and_is_not_audited_in_full(database, monkeypatch):
    owner = tenant()
    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO frontdesk.hr_alerts(tenant_id,label,voice_provider)
               VALUES (%s,'Your OpenAI key stopped working','openai')""",
            (owner.tenant_id,),
        )
    [alert] = inbox(database, owner.tenant_id)["alerts"]
    assert (alert["voice_provider"], alert["resolved_at"]) == ("openai", None)
    agent(monkeypatch, httpx.Response(200, json={}))
    voice_settings.save_key(database, SETTINGS, owner, "openai", KEY)
    [alert] = inbox(database, owner.tenant_id)["alerts"]
    assert alert["resolved_at"]
    [audit] = audits(database, owner)
    assert audit["event_type"] == "voice.key_saved" and KEY not in audit["data"]


def test_recruitment_role_cannot_read_provider_keys(database):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), database.transaction() as connection:
        connection.execute("SELECT ciphertext FROM frontdesk.voice_credentials")


def test_agent_address_is_required():
    with pytest.raises(AppError) as unavailable:
        voice_settings.request(
            Settings.model_construct(voice_agent_url="", voice_agent_token=None), "GET", uuid4()
        )
    assert unavailable.value.status == 503


def test_new_bookings_use_the_chosen_voice_and_old_ones_keep_theirs(
    database, tmp_path, monkeypatch
):
    missed_four_calls(database, tmp_path, monkeypatch)
    latest = """SELECT tenant_id,id,settings_snapshot AS voice FROM frontdesk.screenings
                WHERE frozen_at IS NOT NULL ORDER BY frozen_at DESC LIMIT 1"""
    with database.transaction() as connection:
        booked = connection.execute(latest).fetchone()
    chosen = ("voice", "tts_provider", "allowed_languages")
    assert [booked["voice"][key] for key in chosen] == ["ishita_enhi_customer", "sarvam", ["en-IN"]]
    with psycopg.connect(os.environ["FRONTDESK_PHASE2_TEST_OWNER"]) as owner:
        owner.execute(
            """INSERT INTO frontdesk.voice_preferences
                   (tenant_id,provider,model,voice,voice_name,languages,
                    listening_model,thinking_model)
               VALUES (%s,'openai','gpt-4o-mini-tts','nova','Nova',%s,
                       'saaras:v3-realtime','gemma4')""",
            (booked["tenant_id"], ["en-IN", "hi-IN"]),
        )
    with database.transaction() as connection:
        fresh = frozen_voice(connection, booked["tenant_id"], booked["id"])
        assert connection.execute(latest).fetchone()["voice"] == booked["voice"]
    assert [fresh[key] for key in chosen] == ["nova", "openai", ["en-IN", "hi-IN"]]
    assert (booked["voice"]["models"]["stt"], booked["voice"]["models"]["rp"]) == (
        "saaras:v4",
        "sarvam-105b-conversations",
    )
    assert fresh["models"] == {
        "stt": "saaras:v3-realtime",
        "rp": "gemma4",
        "tts": "gpt-4o-mini-tts",
        "frp": booked["voice"]["models"]["frp"],
        "grader": booked["voice"]["models"]["grader"],
    }
