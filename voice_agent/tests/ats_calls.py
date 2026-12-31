"""Booked ATS screenings and a mocked Plivo account shared by dialing tests and voice sims."""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from conftest import SharedDatabase
from fastapi import FastAPI
from pydantic import SecretStr

from voice_agent.adapters.attempts import Attempts
from voice_agent.adapters.database import Database
from voice_agent.adapters.fixtures import seed
from voice_agent.adapters.plivo import Plivo
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.voice_settings import VoiceSettings
from voice_agent.api import plivo as plivo_api
from voice_agent.cli import FIXTURE
from voice_agent.core.config import MAX_WORKERS, Settings
from voice_agent.modules.screening.contracts import ScreeningFixture
from voice_agent.modules.screening_flows.carrier import FlowsCallService

MOBILE = "+919876543210"
FROM_NUMBER = "+918035737000"
ORIGIN = "https://voice.example.test"
type Handler = Callable[[httpx.Request], httpx.Response]


def run(coroutine: Coroutine[Any, Any, None]) -> None:
    asyncio.run(coroutine, loop_factory=asyncio.SelectorEventLoop)


def live_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mode": "live",
        "ats_enabled": True,
        "plivo_auth_id": "MAFIXTURE",
        "plivo_auth_token": SecretStr("fixture-plivo-token"),
        "plivo_from_number": FROM_NUMBER,
        "public_origin": ORIGIN,
        "sarvam_api_key": SecretStr("fixture-sarvam-key"),
        "dial_policy": "any",
        # Earlier tests leave calls dialing in the shared database; only the limit test caps it.
        "max_concurrent_calls": MAX_WORKERS,
        **overrides,
    }
    return Settings(_env_file=None, **values)


@dataclass
class Booking:
    owner: Database
    db: Database
    tenant: UUID
    screening: UUID
    booking: UUID
    attempt: UUID

    def attempts(self, **options: Any) -> Attempts:
        return Attempts(self.db, ats_enabled=True, **options)

    def calls(self, settings: Settings, carrier: Handler) -> FlowsCallService:
        client = httpx.AsyncClient(transport=httpx.MockTransport(carrier))
        return FlowsCallService(
            settings,
            self.attempts(),
            Screenings(self.db),
            Plivo(settings, client),
            VoiceSettings(self.db, settings),
        )

    async def rows(self, query: str, *args: object) -> list[dict[str, Any]]:
        async with self.owner.transaction() as conn:
            return await (await conn.execute(query, args)).fetchall()

    async def state(self) -> dict[str, Any]:
        [screening] = await self.rows(
            """SELECT status,handoff_reason,grading_status,grading_revision,finalized_at
               FROM screenings WHERE id=%s""",
            self.screening,
        )
        [booking] = await self.rows(
            "SELECT status FROM screening_bookings WHERE id=%s", self.booking
        )
        return {
            **screening,
            "booking": booking["status"],
            "attempts": [
                (row["status"], row["outcome"])
                for row in await self.rows(
                    """SELECT status,outcome FROM call_attempts WHERE screening_id=%s
                       ORDER BY created_at,attempt_number""",
                    self.screening,
                )
            ],
            "alerts": [
                row["label"]
                for row in await self.rows(
                    "SELECT label FROM hr_alerts WHERE tenant_id=%s", self.tenant
                )
            ],
            "follow_ups": [
                row["kind"]
                for row in await self.rows(
                    """SELECT payload->>'kind' AS kind FROM workflow_jobs
                       WHERE tenant_id=%s AND job_type='screening_follow_up'""",
                    self.tenant,
                )
            ],
            "grades": [
                row["dedupe_key"]
                for row in await self.rows(
                    """SELECT dedupe_key FROM workflow_jobs
                       WHERE tenant_id=%s AND job_type='grade_screening' ORDER BY created_at""",
                    self.tenant,
                )
            ],
        }

    async def answered(self, attempt_id: UUID | None = None) -> None:
        attempts = self.attempts()
        attempt = await attempts.get(attempt_id or self.attempt)
        assert attempt and await attempts.reserve(attempt)
        assert await attempts.bind(attempt, str(uuid4()), answered=True)

    async def queued_retry(self) -> UUID | None:
        rows = await self.rows(
            "SELECT id FROM call_attempts WHERE booking_id=%s AND status='queued'", self.booking
        )
        return rows[0]["id"] if rows else None


async def ats_booking(shared: SharedDatabase, phone: str = MOBILE) -> Booking:
    """Seed a booked screening, queue its first call and move it into an ATS workspace."""
    owner, db = Database(shared.owner), Database(shared.runtime)
    fixture = ScreeningFixture.model_validate_json(FIXTURE.read_bytes())
    screening, booking = await seed(owner, fixture, phone, "shubh_enhi_ads", None, accepted=True)
    attempt = await Attempts(db).queue(screening, booking)
    async with owner.transaction() as conn:
        tenant = await (
            await conn.execute(
                """UPDATE tenants t SET slug='recruitment-' || t.id::text FROM screenings s
                   WHERE s.id=%s AND t.id=s.tenant_id RETURNING t.id""",
                (screening,),
            )
        ).fetchone()
    assert tenant is not None
    return Booking(owner, db, tenant["id"], screening, booking, attempt)


def accepted(request: httpx.Request) -> httpx.Response:
    return httpx.Response(201, json={"request_uuid": f"request-{uuid4()}"})


async def detect_machine(
    booking: Booking, attempt_id: UUID, carrier: Handler, monkeypatch: pytest.MonkeyPatch
) -> httpx.Response:
    """Post Plivo's asynchronous machine-detection result for a bound call."""
    attempt = await booking.attempts().get(attempt_id)
    assert attempt and attempt.provider_call_id
    settings = live_settings()
    monkeypatch.setattr(plivo_api, "is_signed", lambda *args, **kwargs: True)
    app = FastAPI()
    app.include_router(plivo_api.routes(settings, booking.calls(settings, carrier)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        return await client.post(
            f"/plivo/machine/{attempt.id}",
            content=f"CallUUID={attempt.provider_call_id}&Machine=true",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )


async def resume_with_new_booking(booking: Booking) -> UUID:
    """Mirror the recruiter's ATS resume: clear the result, book a new slot, queue a call."""
    await booking.rows(
        """UPDATE screenings SET status='awaiting_rebooking',handoff_reason=NULL,
                  handoff_status=NULL,finalized_at=NULL,grading_status='pending'
           WHERE id=%s RETURNING id""",
        booking.screening,
    )
    [rebooked] = await booking.rows(
        """INSERT INTO screening_bookings (tenant_id,screening_id,capacity_slot,starts_at,
                  ends_at,consent_notice_version,consent_notice_text,consent_accepted_at)
           SELECT tenant_id,screening_id,capacity_slot,now(),now()+interval '30 minutes',
                  consent_notice_version,consent_notice_text,now()
           FROM screening_bookings WHERE id=%s RETURNING id""",
        booking.booking,
    )
    [attempt] = await booking.rows(
        """INSERT INTO call_attempts (tenant_id,screening_id,booking_id,dial_key,
                  attempt_kind,attempt_number,to_phone_e164)
           SELECT tenant_id,screening_id,%s,%s,'initial',1,to_phone_e164
           FROM call_attempts WHERE id=%s RETURNING id""",
        rebooked["id"],
        f"initial:{rebooked['id']}",
        booking.attempt,
    )
    await booking.rows(
        "UPDATE screenings SET status='booked' WHERE id=%s RETURNING id", booking.screening
    )
    return UUID(str(attempt["id"]))
