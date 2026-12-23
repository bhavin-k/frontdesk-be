"""Orchestrate outbound reservations, callbacks and single-session finalization."""

import asyncio
import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
from fastapi import WebSocket
from langfuse import Langfuse
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from voice_agent.adapters.attempts import RECONNECT_MINIMUM_TIME, TERMINAL_STATUSES, Attempts
from voice_agent.adapters.fake_call import run_fake_call
from voice_agent.adapters.plivo import TERMINAL_CARRIER_STATES, DialRejected, Plivo
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.voice_settings import VoiceSettings
from voice_agent.core.config import Settings, india_phone
from voice_agent.core.observability import annotate, observe
from voice_agent.modules.screening.contracts import Attempt, Job, Outcome
from voice_agent.modules.screening.session import ScreeningSession
from voice_agent.prompts.loader import validate_screening_prompts

logger = logging.getLogger(__name__)


class CallService(ABC):
    """Keep one media session per attempt and hand off persisted results to grading."""

    def __init__(
        self,
        settings: Settings,
        attempts: Attempts,
        screenings: Screenings,
        plivo: Plivo | None,
        voice: VoiceSettings,
    ) -> None:
        self.settings, self.attempts, self.screenings, self.plivo = (
            settings,
            attempts,
            screenings,
            plivo,
        )
        self.voice = voice
        self.telemetry: Langfuse | None = None
        self.active: dict[UUID, asyncio.Event] = {}

    async def dial(self, job: Job, attempt_id: UUID) -> None:
        """Process a durable dial without resubmitting an ambiguous request."""
        attempt = await self.attempts.get(attempt_id)
        if attempt is None or attempt.tenant_id != job.tenant_id:
            raise ValueError("Job attempt was not found in its tenant.")
        if attempt.status == "dial_unknown":
            await self.attempts.schedule_reconciliation(attempt)
            return
        if attempt.status != "queued":
            return
        if attempt.attempt_kind == "reconnect":
            deadline = await self.attempts.resume_deadline(attempt)
            if deadline and datetime.now(UTC) + RECONNECT_MINIMUM_TIME >= deadline:
                await self.attempts.finish(attempt, "disconnected")
                return
        live = self.plivo is not None
        destination = india_phone(attempt.to_phone_e164, live=live)
        if live and destination not in self.settings.allowed_destinations():
            logger.warning(
                "screening_dial_blocked",
                extra={"attempt_id": str(attempt.id), "reason": "destination_not_allowed"},
            )
            await self.attempts.finish(attempt, "failed")
            return
        screening = await self.screenings.snapshot(attempt.tenant_id, attempt.screening_id)
        if live:
            stored = await self.voice.read()
            config = screening.config
            providers = {
                config.rp_provider,
                config.stt_provider,
                config.tts_provider,
                config.grader_provider,
            }
            if any(self.voice.key(stored, provider) is None for provider in providers):
                logger.warning(
                    "screening_dial_blocked",
                    extra={"attempt_id": str(attempt.id), "reason": "provider_key_missing"},
                )
                await self.attempts.finish(attempt, "failed")
                return
            try:
                validate_screening_prompts(screening.config.prompt_versions)
            except ValueError:
                logger.info("screening_prompt_unavailable", extra={"attempt_id": str(attempt.id)})
                await self.attempts.finish(attempt, "failed")
                return
        if not await self.attempts.reserve(attempt):
            current = await self.attempts.get(attempt.id)
            if current and current.status == "queued":
                logger.warning(
                    "screening_dial_blocked",
                    extra={"attempt_id": str(attempt.id), "reason": "booking_unavailable"},
                )
                await self.attempts.finish(current, "failed")
            return
        if self.plivo is None:
            await self.fake(attempt)
            return
        with observe("voice.carrier_dial", as_type="tool", provider="plivo") as observation:
            try:
                request_id = await self.plivo.dial(
                    attempt.id, destination, screening.config.duration_seconds
                )
            except DialRejected:
                annotate(observation, level="ERROR", status="dial_rejected")
                await self.attempts.finish(attempt, "failed")
                return
            except (httpx.HTTPError, ValidationError):
                annotate(observation, level="WARNING", status="dial_outcome_unknown")
                logger.info("dial_outcome_unknown", extra={"attempt_id": str(attempt.id)})
            else:
                await self.attempts.note_request(attempt, request_id)
                annotate(observation, output={"submitted": True})
        await self.attempts.schedule_reconciliation(attempt)

    async def reconcile(self, job: Job, attempt_id: UUID) -> bool:
        """Return true when reconciliation can stop and false to retry the lookup."""
        attempt = await self.attempts.get(attempt_id)
        if attempt is None or attempt.tenant_id != job.tenant_id:
            raise ValueError("Job attempt was not found in its tenant.")
        if attempt.status in TERMINAL_STATUSES or attempt.id in self.active:
            return True
        provider_status = None
        if self.plivo is not None and attempt.provider_call_id:
            with observe(
                "voice.carrier_status", as_type="retriever", provider="plivo"
            ) as observation:
                try:
                    provider_status = await self.plivo.status(attempt.provider_call_id)
                except (httpx.HTTPError, ValueError):
                    annotate(observation, level="WARNING", status="carrier_status_unavailable")
                    logger.warning(
                        "carrier_status_unavailable", extra={"attempt_id": str(attempt.id)}
                    )
        if provider_status == "active":
            return True
        if provider_status is not None and provider_status in TERMINAL_CARRIER_STATES:
            await self.attempts.finish(attempt, carrier_outcome(attempt, provider_status))
            return True
        if job.attempt_count >= job.max_attempts:
            await self.attempts.finish(attempt, "failed", unknown=True)
            return True
        return False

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
        snapshot = await self.screenings.snapshot(attempt.tenant_id, attempt.screening_id)
        saved = await self.screenings.saved_progress(attempt)
        sequence = await self.screenings.next_sequence(attempt)
        deadline = (
            await self.attempts.resume_deadline(attempt)
            if attempt.attempt_kind == "reconnect"
            else None
        )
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
    if status in {"failed", "cancel", "cancelled", "canceled"}:
        return "failed"
    if status in {"voicemail", "machine"}:
        return "voicemail"
    if status in {"timeout", "no_answer", "no-answer"}:
        return "no_answer"
    return "disconnected" if attempt.answered_at else "no_answer"
