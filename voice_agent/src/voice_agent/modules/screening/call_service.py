"""Orchestrate outbound reservations, callbacks and single-session finalization."""

import asyncio
import logging
from abc import ABC, abstractmethod
from contextlib import suppress
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
from fastapi import WebSocket
from langfuse import Langfuse
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from voice_agent.adapters.attempts import (
    RECONNECT_MINIMUM_TIME,
    STALE_CALL_AGE,
    TERMINAL_STATUSES,
    Attempts,
)
from voice_agent.adapters.company_voice import CompanyVoice
from voice_agent.adapters.fake_call import run_fake_call
from voice_agent.adapters.plivo import (
    TERMINAL_CARRIER_STATES,
    DialRejected,
    DialRetryable,
    Plivo,
)
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.voice_settings import VoiceSettings
from voice_agent.core.config import Settings, india_mobile, india_phone
from voice_agent.core.observability import annotate, observe
from voice_agent.modules.screening.contracts import Attempt, Job, Outcome
from voice_agent.modules.screening.session import Phase, ScreeningSession
from voice_agent.prompts.loader import validate_screening_prompts

logger = logging.getLogger(__name__)
NOT_MOBILE = "Call blocked · the confirmed number is not an Indian mobile"
NOT_ALLOWED = "Call blocked · the number is not on the test allowlist"
SETUP_INCOMPLETE = "Call not placed · voice setup is incomplete"
CARRIER_REJECTED = "Call not placed · the carrier rejected the request"
CARRIER_UNAVAILABLE = "Call not placed · the carrier is unavailable"
STATUS_UNKNOWN = "Call status unknown · check the call with the candidate"
CALL_NOT_STARTED = "Call not placed · the call could not be started"


# Plivo also reports a person's short "Hello?" as a machine, so the call gets this long to
# confirm a name, which a voicemail greeting cannot do.
VOICEMAIL_GRACE_SECONDS = 25


class LinesBusy(Exception):
    """Every carrier channel is in use; the dial waits without spending an attempt."""


class CallService(ABC):
    """Keep one media session per attempt and hand off persisted results to grading."""

    def __init__(
        self,
        settings: Settings,
        attempts: Attempts,
        screenings: Screenings,
        plivo: Plivo | None,
        voice: VoiceSettings,
        company_voice: CompanyVoice | None = None,
    ) -> None:
        self.settings, self.attempts, self.screenings, self.plivo = (
            settings,
            attempts,
            screenings,
            plivo,
        )
        self.voice, self.company_voice = voice, company_voice
        self.telemetry: Langfuse | None = None
        self.active: dict[UUID, asyncio.Event] = {}
        self.sessions: dict[UUID, ScreeningSession] = {}

    async def dial(self, job: Job, attempt_id: UUID) -> bool:
        """Process a durable dial; return false to retry it after a temporary carrier error."""
        attempt = await self.attempts.get(attempt_id)
        if attempt is None or attempt.tenant_id != job.tenant_id:
            raise ValueError("Job attempt was not found in its tenant.")
        if attempt.status == "dial_unknown":
            await self.attempts.schedule_reconciliation(attempt)
            return True
        if attempt.status != "queued":
            return True
        deadline = await self.attempts.resume_deadline(attempt)
        if deadline and datetime.now(UTC) + RECONNECT_MINIMUM_TIME >= deadline:
            await self.attempts.finish(attempt, "disconnected")
            return True
        live = self.plivo is not None
        try:
            destination = (
                india_mobile(attempt.to_phone_e164)
                if live
                else india_phone(attempt.to_phone_e164, live=False)
            )
        except ValueError:
            await self.block(attempt, "destination_not_mobile", NOT_MOBILE)
            return True
        if (
            live
            and self.settings.dial_policy == "allowlist"
            and destination not in self.settings.allowed_destinations()
        ):
            await self.block(attempt, "destination_not_allowed", NOT_ALLOWED)
            return True
        screening = await self.screenings.snapshot(attempt.tenant_id, attempt.screening_id)
        if live:
            stored = await self.voice.read()
            config = screening.config
            providers = {
                config.rp_provider,
                config.stt_provider,
                config.grader_provider,
            }
            # A company voice without a usable key falls back to the platform voice.
            if self.company_voice is None:
                providers.add(config.tts_provider)
            if any(self.voice.key(stored, provider) is None for provider in providers):
                await self.block(attempt, "provider_key_missing", SETUP_INCOMPLETE)
                return True
            try:
                validate_screening_prompts(screening.config.prompt_versions)
            except ValueError:
                await self.block(attempt, "prompt_unavailable", SETUP_INCOMPLETE)
                return True
        # Plivo rejects calls over the channel limit; its 429 still covers a race past this check.
        if live and await self.attempts.live_calls() >= self.settings.max_concurrent_calls:
            raise LinesBusy()
        if live and self.company_voice:
            await self.company_voice.check_before_call(attempt.tenant_id, screening.config)
        if not await self.attempts.reserve(attempt):
            current = await self.attempts.get(attempt.id)
            if current and current.status == "queued":
                logger.warning(
                    "screening_dial_blocked",
                    extra={"attempt_id": str(attempt.id), "reason": "booking_unavailable"},
                )
                await self.attempts.finish(current, "failed")
            return True
        if self.plivo is None:
            await self.fake(attempt)
            return True
        with observe("voice.carrier_dial", as_type="tool", provider="plivo") as observation:
            try:
                request_id = await self.plivo.dial(
                    attempt.id, destination, screening.config.duration_seconds
                )
            except DialRetryable:
                annotate(observation, level="WARNING", status="dial_retryable")
                await self.attempts.release(attempt)
                if job.attempt_count < job.max_attempts:
                    return False
                await self.attempts.finish(attempt, "failed", alert=CARRIER_UNAVAILABLE)
                return True
            except DialRejected:
                annotate(observation, level="ERROR", status="dial_rejected")
                await self.attempts.finish(attempt, "failed", alert=CARRIER_REJECTED)
                return True
            except (httpx.HTTPError, ValidationError):
                annotate(observation, level="WARNING", status="dial_outcome_unknown")
                logger.info("dial_outcome_unknown", extra={"attempt_id": str(attempt.id)})
            else:
                await self.attempts.note_request(attempt, request_id)
                annotate(observation, output={"submitted": True})
        await self.attempts.schedule_reconciliation(attempt)
        return True

    async def abandon(self, job: Job, attempt_id: UUID) -> None:
        """Hand an attempt whose job ran out of retries to a recruiter instead of leaving it."""
        attempt = await self.attempts.get(attempt_id)
        if (
            attempt is None
            or attempt.tenant_id != job.tenant_id
            or attempt.status in TERMINAL_STATUSES
            or attempt.id in self.active
        ):
            return
        logger.warning("screening_dial_abandoned", extra={"attempt_id": str(attempt.id)})
        if attempt.status == "queued":
            await self.attempts.finish(attempt, "failed", alert=CALL_NOT_STARTED)
        else:
            await self.attempts.finish(attempt, "failed", unknown=True, alert=STATUS_UNKNOWN)

    async def block(self, attempt: Attempt, reason: str, alert: str) -> None:
        """Hand a call that cannot be placed to a recruiter instead of cancelling it."""
        logger.warning(
            "screening_dial_blocked", extra={"attempt_id": str(attempt.id), "reason": reason}
        )
        await self.attempts.finish(attempt, "failed", alert=alert)

    async def carrier_status(self, attempt: Attempt) -> str | None:
        """Ask Plivo for the call state; None means the carrier cannot say."""
        if self.plivo is None or not attempt.provider_call_id:
            return None
        with observe("voice.carrier_status", as_type="retriever", provider="plivo") as observation:
            try:
                return await self.plivo.status(attempt.provider_call_id)
            except (httpx.HTTPError, ValueError):
                annotate(observation, level="WARNING", status="carrier_status_unavailable")
                logger.warning("carrier_status_unavailable", extra={"attempt_id": str(attempt.id)})
                return None

    async def reconcile(self, job: Job, attempt_id: UUID) -> bool:
        """Return true when reconciliation can stop and false to retry the lookup."""
        attempt = await self.attempts.get(attempt_id)
        if attempt is None or attempt.tenant_id != job.tenant_id:
            raise ValueError("Job attempt was not found in its tenant.")
        if attempt.status in TERMINAL_STATUSES or attempt.id in self.active:
            return True
        provider_status = await self.carrier_status(attempt)
        if provider_status == "active":
            return True
        if provider_status is not None and provider_status in TERMINAL_CARRIER_STATES:
            await self.attempts.finish(attempt, carrier_outcome(attempt, provider_status))
            return True
        if job.attempt_count >= job.max_attempts:
            await self.attempts.finish(attempt, "failed", unknown=True, alert=STATUS_UNKNOWN)
            return True
        return False

    async def sweep(self) -> None:
        """Close calls whose hangup never arrived and fetch carrier records that came late."""
        for attempt in await self.attempts.stale(STALE_CALL_AGE):
            status = await self.carrier_status(attempt)
            logger.warning(
                "stale_call_swept", extra={"attempt_id": str(attempt.id), "carrier": status}
            )
            if event := self.active.get(attempt.id):
                event.set()
            if status is not None and status in TERMINAL_CARRIER_STATES:
                await self.attempts.finish(attempt, carrier_outcome(attempt, status))
            else:
                await self.attempts.finish(attempt, "failed", unknown=True, alert=STATUS_UNKNOWN)
        for attempt in await self.attempts.missing_carrier_record():
            await self.save_carrier_trace(attempt)

    async def voicemail(self, attempt: Attempt) -> None:
        """End a call a machine answered; the attempt is retried and never graded."""
        if session := self.sessions.get(attempt.id):
            with suppress(TimeoutError):
                async with asyncio.timeout(VOICEMAIL_GRACE_SECONDS):
                    while session.phase is Phase.IDENTITY and attempt.id in self.active:
                        await asyncio.sleep(1)
            if session.phase is not Phase.IDENTITY or attempt.id not in self.active:
                logger.info("machine_detection_ignored", extra={"attempt_id": str(attempt.id)})
                return
        if self.plivo is not None and attempt.provider_call_id:
            try:
                await self.plivo.hangup(attempt.provider_call_id)
            except httpx.HTTPError:
                logger.warning("hangup_unconfirmed", extra={"attempt_id": str(attempt.id)})
        await self.attempts.finish(attempt, "voicemail")
        if event := self.active.get(attempt.id):
            event.set()

    async def fake(self, attempt: Attempt) -> None:
        """Use fictional speech with the same session and result persistence."""
        call_id = str(uuid4())
        if not await self.attempts.bind(attempt, call_id, answered=True):
            raise RuntimeError("Could not bind the fake call.")
        session = await self.new_session(attempt)
        try:
            await run_fake_call(session)
        except (ValueError, RuntimeError):
            await self.attempts.finish(attempt, "failed")
            raise
        await self.attempts.finish(attempt, "completed")

    async def new_session(self, attempt: Attempt) -> ScreeningSession:
        """Read frozen inputs when a media session starts."""
        snapshot = await self.screenings.snapshot(
            attempt.tenant_id, attempt.screening_id, attempt.booking_id
        )
        saved = await self.screenings.saved_progress(attempt)
        sequence = await self.screenings.next_sequence(attempt)
        deadline = await self.attempts.resume_deadline(attempt)
        return ScreeningSession(
            attempt,
            snapshot,
            self.screenings,
            sequence,
            saved_progress=saved,
            resume_deadline=deadline,
        )

    @abstractmethod
    async def stream(self, websocket: WebSocket, attempt: Attempt, stream_id: str) -> None:
        """Run the live media session for a carrier stream."""

    async def save_carrier_trace(self, attempt: Attempt) -> None:
        """Capture charges from the actual Plivo CDR when available."""
        if self.plivo is None or not attempt.provider_call_id:
            return
        try:
            record = await self.plivo.call_record(attempt.provider_call_id)
            if record is None:
                await asyncio.sleep(1)
                record = await self.plivo.call_record(attempt.provider_call_id)
            if record is not None:
                await self.attempts.save_trace(attempt, "carrier", record)
        except (httpx.HTTPError, DatabaseError, ValueError):
            logger.info("carrier_trace_unavailable", extra={"attempt_id": str(attempt.id)})

    async def terminal(self, attempt: Attempt, status: str) -> None:
        """Let live media finish its transcript before committing a terminal callback."""
        if event := self.active.get(attempt.id):
            event.set()
        else:
            await self.attempts.finish(attempt, carrier_outcome(attempt, status))


def carrier_outcome(attempt: Attempt, status: str) -> Outcome:
    """Normalize the small set of carrier statuses used by standalone screening."""
    if status in {"busy"}:
        return "busy"
    if status in {"voicemail", "machine"}:
        return "voicemail"
    if status in {"timeout", "no_answer", "no-answer"}:
        return "no_answer"
    # Indian carriers report a declined ring as "failed" (Internal Error From Carrier), so a
    # carrier failure is an unreached call to retry, never a reason to cancel the screening.
    return "disconnected" if attempt.answered_at else "no_answer"
