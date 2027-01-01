"""Bind signed outbound calls to the Flows media runtime."""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import WebSocket
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from voice_agent.adapters.attempts import keeps_no_capture
from voice_agent.adapters.recordings import LocalRecording, RecordingAsset
from voice_agent.core.config import TTS_MODEL
from voice_agent.core.observability import Observation, annotate, screening_session, workflow
from voice_agent.modules.screening.acknowledgement import load_bundle
from voice_agent.modules.screening.call_service import CallService
from voice_agent.modules.screening.closing import close_reason_text
from voice_agent.modules.screening.contracts import (
    Attempt,
    CloseReason,
    Job,
    Outcome,
    TranscriptTurn,
)
from voice_agent.modules.screening.session import ScreeningSession
from voice_agent.modules.screening.telemetry import (
    MAX_TRANSCRIPT_TURNS,
    call_output,
    export_call_metrics,
)
from voice_agent.modules.screening.trace import CallTrace
from voice_agent.modules.screening_flows.pipeline import run_flow_call, warm_up

logger = logging.getLogger(__name__)
TRACE_FLUSH_SECONDS = 15
TRANSCRIPT_READ_SECONDS = 2
LOCAL_LANGFUSE_HOSTS = {"localhost", "127.0.0.1", "::1"}


class FlowsTrace(CallTrace):
    """Include node transitions alongside shared call metrics."""

    def emit(self, record: logging.LogRecord) -> None:
        if (
            record.getMessage() == "screening_flow_node"
            and record.__dict__.get("attempt_id") == self.attempt_id
        ):
            self.add(
                "screening_flow_node",
                **{
                    key: record.__dict__.get(key)
                    for key in ("node", "previous_node", "action", "turn", "question_position")
                },
            )
        else:
            super().emit(record)


class FlowsCallService(CallService):
    """Use the existing outbound job and storage contracts with Flows media."""

    async def dial(self, job: Job, attempt_id: UUID) -> bool:
        """Warm the media pipeline before ringing the candidate."""
        if self.plivo is not None:
            await asyncio.to_thread(warm_up)
        return await super().dial(job, attempt_id)

    async def stream(self, websocket: WebSocket, attempt: Attempt, stream_id: str) -> None:
        plivo, call_id = self.plivo, attempt.provider_call_id
        if plivo is None or call_id is None or attempt.id in self.active:
            await websocket.close(code=1008)
            return

        with workflow(
            self.telemetry,
            "voice.live",
            flow="voice.screening",
            session=screening_session(attempt.tenant_id, attempt.screening_id),
            as_type="agent",
            input_fields={"pipeline": "pipecat_flows"},
        ) as observation:
            if observation is not None:
                logger.info(
                    "voice_live_trace",
                    extra={"attempt_id": str(attempt.id), "trace_id": observation.trace_id},
                )
            await self.run_stream(websocket, attempt, stream_id, observation)

    async def _trace_turns(
        self, attempt: Attempt, session: ScreeningSession | None, reason: str
    ) -> tuple[list[TranscriptTurn], str]:
        if reason == CloseReason.CONSENT_WITHDRAWN:
            return [], "consent_withdrawn"
        if session is None or session.screening_started_at is None:
            return [], "screening_not_started"
        if urlsplit(self.settings.langfuse_base_url).hostname not in LOCAL_LANGFUSE_HOSTS:
            return [], "local_langfuse_required"
        try:
            async with asyncio.timeout(TRANSCRIPT_READ_SECONDS):
                turns = await self.screenings.transcript_since(
                    attempt, session.screening_started_at, limit=MAX_TRANSCRIPT_TURNS + 1
                )
        except (DatabaseError, TimeoutError, ValidationError):
            logger.warning("langfuse_transcript_read_failed", extra={"attempt_id": str(attempt.id)})
            return [], "unavailable"
        return turns, "captured"

    async def run_stream(
        self,
        websocket: WebSocket,
        attempt: Attempt,
        stream_id: str,
        observation: Observation | None,
    ) -> None:
        plivo, call_id = self.plivo, attempt.provider_call_id
        assert plivo is not None and call_id is not None
        carrier_end = asyncio.Event()
        self.active[attempt.id] = carrier_end
        session: ScreeningSession | None = None
        asset: RecordingAsset | None = None
        outcome: Outcome = "failed"
        failure_reason = "voice_setup_failed"
        attempt_id = str(attempt.id)
        trace = FlowsTrace(attempt_id)
        trace.add("pipeline_selected", implementation="pipecat_flows")
        arrival: dict[str, object] = {"stream_id": stream_id}
        if attempt.answered_at:
            arrival["latency_ms"] = round(
                (datetime.now(UTC) - attempt.answered_at).total_seconds() * 1000
            )
        trace.add("plivo_stream_started", **arrival)
        service_logger = logging.getLogger("voice_agent")
        service_logger.addHandler(trace)

        async def hangup() -> None:
            try:
                await plivo.hangup(call_id)
            except httpx.HTTPError:
                logger.warning("hangup_unconfirmed", extra={"attempt_id": attempt_id})
            else:
                logger.info("hangup_accepted", extra={"attempt_id": attempt_id})

        async def flush(snapshot: dict[str, object] | None = None) -> None:
            try:
                await self.attempts.save_trace(attempt, "live", snapshot or trace.snapshot())
            except DatabaseError:
                logger.warning("call_trace_write_failed", extra={"attempt_id": attempt_id})

        async def checkpoints() -> None:
            while True:
                await asyncio.sleep(TRACE_FLUSH_SECONDS)
                await flush()

        trace_task = asyncio.create_task(checkpoints())
        try:
            stored = await self.voice.read()
            session = self.sessions[attempt.id] = await self.new_session(attempt)
            config = session.snapshot.config
            if self.company_voice:
                config, tts_key = await self.company_voice.for_call(attempt.tenant_id, config)
                session.snapshot = session.snapshot.model_copy(update={"config": config})
            else:
                tts_key = self.voice.key(stored, config.tts_provider)
            annotate(
                observation,
                input_fields={
                    "pipeline": "pipecat_flows",
                    "language": session.language,
                    "duration_seconds": config.duration_seconds,
                    "question_count": len(session.snapshot.questions),
                },
            )
            trace.add(
                "models_selected",
                models=config.models,
                pace=config.tts_pace,
                providers={
                    "stt": config.stt_provider,
                    "tts": config.tts_provider,
                    "rp": config.rp_provider,
                    "frp": config.frp_provider,
                    "grader": config.grader_provider,
                },
                reasoning={
                    "rp": config.rp_reasoning,
                    "frp": config.frp_reasoning,
                    "grader": config.grader_reasoning,
                },
                initial_language=session.language,
                allowed_languages=session.allowed_languages,
            )
            rp_key = self.voice.key(stored, config.rp_provider)
            stt_key = self.voice.key(stored, config.stt_provider)
            if rp_key is None or stt_key is None or tts_key is None:
                failure_reason = "provider_credentials_missing"
                await websocket.close(code=1011)
                return
            bundle = load_bundle(self.settings.acknowledgement_dir, config.acknowledgement_version)
            if bundle and (
                bundle.voice != config.voice
                or bundle.tts_model != config.models.get("tts", TTS_MODEL)
                or bundle.tts_provider != config.tts_provider
            ):
                raise ValueError("Acknowledgement bundle uses a different voice or TTS model.")
            recording = LocalRecording() if config.record_audio else None
            failure_reason = "voice_pipeline_failed"
            outcome = await run_flow_call(
                websocket,
                session,
                stream_id,
                rp_key.get_secret_value(),
                bundle,
                hangup,
                carrier_end,
                recording,
                tts_key=tts_key.get_secret_value(),
                stt_key=stt_key.get_secret_value(),
            )
            if recording and not keeps_no_capture(outcome, bool(session.screening_started_at)):
                try:
                    asset = await recording.save(attempt.id)
                except OSError:
                    logger.warning("local_recording_failed", extra={"attempt_id": attempt_id})
        finally:
            try:
                if outcome == "failed":
                    await hangup()
                trace_task.cancel()
                with suppress(asyncio.CancelledError):
                    await trace_task
                end_reason = session.end_reason if session else None
                reason = (
                    end_reason.value
                    if end_reason
                    else (failure_reason if outcome == "failed" else outcome)
                )
                reason_text = close_reason_text(reason)
                question = session.question if session and session.screening_started_at else None
                logger.info(
                    "screening_call_ended",
                    extra={
                        "attempt_id": attempt_id,
                        "turn": session.turn if session else 0,
                        "question_position": question.position if question else None,
                        "outcome": outcome,
                        "reason": reason,
                        "reason_text": reason_text,
                    },
                )
                snapshot = trace.snapshot()
                await flush(snapshot)
                closure: dict[str, object] = {"reason": reason, "reason_text": reason_text}
                partial = None
                if session is not None:
                    started = session.screening_started_at
                    closure.update(
                        {
                            "screening_started_at": started.isoformat() if started else None,
                            "duration_seconds": session.snapshot.config.duration_seconds,
                            "active_language": session.language,
                            "warning_count": session.warning_count,
                        }
                    )
                    if late := session.late_evidence():
                        closure["late_evidence"] = late
                    if (
                        outcome in {"timeout", "disconnected", "failed"}
                        or session.end_reason is CloseReason.CANDIDATE_ENDED
                    ):
                        partial = session.partial_answer()
                await self.attempts.finish(
                    attempt, outcome, recording=asset, closure=closure, partial=partial
                )
                if observation is not None:
                    turns, transcript_status = await self._trace_turns(attempt, session, reason)
                    annotate(
                        observation,
                        level="ERROR" if outcome == "failed" else None,
                        status=reason,
                        outcome=outcome,
                        turns=session.turn if session else 0,
                        output=call_output(
                            trace,
                            turns,
                            outcome=outcome,
                            reason=reason,
                            transcript_status=transcript_status,
                        ),
                    )
                    export_call_metrics(observation, trace, snapshot)
                await self.save_carrier_trace(attempt)
            finally:
                service_logger.removeHandler(trace)
                self.active.pop(attempt.id, None)
                self.sessions.pop(attempt.id, None)
