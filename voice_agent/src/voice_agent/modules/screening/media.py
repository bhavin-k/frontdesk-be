"""Plivo playback checkpoints and arbitration between cached and regular speech."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

from pipecat.frames.frames import (
    AggregatedTextFrame,
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndFrame,
    Frame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStoppedFrame,
)
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.serializers.plivo import PlivoFrameSerializer

from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.modules.screening.acknowledgement import ACK_MAX_SECONDS, Clip
from voice_agent.modules.screening.contracts import CloseReason
from voice_agent.modules.screening.session import ScreeningSession

logger = logging.getLogger(__name__)
GOODBYE_MARK = "frontdesk-goodbye"
GOODBYE_TIMEOUT_SECONDS = 5.0
GOODBYE_TAIL_MS = 120
GOODBYE_PAUSE_SECONDS = 0.35
WAIT_PROMPT_MARK = "frontdesk-wait"
PCM_SAMPLE_WIDTH = 2


class PlivoMedia(PlivoFrameSerializer):
    """Keep carrier playback events separate from conversation frames."""

    def __init__(self, stream_id: str) -> None:
        super().__init__(
            stream_id,
            params=PlivoFrameSerializer.InputParams(auto_hang_up=False),
        )
        self.stream_id = stream_id
        self._markers: dict[str, asyncio.Event] = {}

    def mark(self, name: str) -> OutputTransportMessageFrame:
        """Create an ordered checkpoint frame for the carrier audio queue."""
        self._markers.setdefault(name, asyncio.Event())
        return OutputTransportMessageFrame(
            {
                "event": "checkpoint",
                "streamId": self.stream_id,
                "name": name,
            }
        )

    async def played(self, name: str, timeout: float) -> bool:
        """Wait briefly for acknowledgement, including when it arrived early."""
        event = self._markers.setdefault(name, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout)
            return True
        except TimeoutError:
            return False
        finally:
            self._markers.pop(name, None)

    async def deserialize(self, data: str | bytes) -> Frame | None:
        """Consume carrier playback confirmations for our active stream."""
        try:
            message = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(message, dict):
            return None
        if message.get("event") == "playedStream":
            name = message.get("name")
            if (
                isinstance(name, str)
                and message.get("streamId") == self.stream_id
                and (marker := self._markers.get(name))
            ):
                marker.set()
            return None
        return await super().deserialize(data)


@dataclass
class AcknowledgementFrame(Frame):
    """A prepared clip scoped to the current caller turn."""

    clip: Clip
    turn: int


@dataclass
class WaitPromptFrame(TTSSpeakFrame):
    """Synthesize a short fallback for a turn without a cached clip."""

    turn: int = 0


async def play_goodbye(
    worker: PipelineWorker,
    playback: PlaybackArbiter,
    session: ScreeningSession,
    hangup: Callable[[], Awaitable[None]],
    carrier_end: asyncio.Event,
    *,
    spoken_text: str | None = None,
) -> None:
    """Drain the goodbye and end the call even when Plivo sends no checkpoint."""
    if carrier_end.is_set():
        return
    text = spoken_text or session.goodbye()
    try:
        await worker.queue_frame(InterruptionFrame())
        if session.end_reason in (CloseReason.TIME_LIMIT, CloseReason.CALL_TIME_LIMIT):
            await asyncio.sleep(GOODBYE_PAUSE_SECONDS)
        goodbye = TTSSpeakFrame(text, append_to_context=False, text_type=GOODBYE_MARK)
        goodbye.interruptible = False
        await worker.queue_frame(goodbye)
        try:
            await asyncio.wait_for(playback.goodbye_queued.wait(), GOODBYE_TIMEOUT_SECONDS)
        except TimeoutError:
            queued = played = False
        else:
            queued = True
            # The transport may still be sending the audio in real time ahead of the checkpoint.
            played = await playback.media.played(
                GOODBYE_MARK, playback.goodbye_audio_seconds + GOODBYE_TIMEOUT_SECONDS
            )
        logger.info(
            "goodbye_playback",
            extra={"attempt_id": str(session.attempt.id), "queued": queued, "played": played},
        )
        if played:
            await session.record("agent", text)
    finally:
        try:
            if not carrier_end.is_set():
                await hangup()
        finally:
            await worker.queue_frame(EndFrame())


class PlaybackArbiter(FrameProcessor):
    """Play one eligible cached clip and handle ordered goodbye checkpoints."""

    def __init__(self, session: ScreeningSession, media: PlivoMedia) -> None:
        super().__init__()
        self.session = session
        self.media = media
        self.first_audio = monotonic()
        self.utterance_end: float | None = None
        self.last_rp_turn = -1
        self.last_ack_turn = -1
        self.goodbye_audio_context: str | None = None
        self.goodbye_audio_seconds = 0.0
        self.wait_audio_context: str | None = None
        self.goodbye_has_audio = False
        self.goodbye_queued = asyncio.Event()
        self._playing: tuple[str, Clip, int] | None = None
        self._interrupted = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Forward audio in a predictable order and cancel filler on barge-in."""
        await super().process_frame(frame, direction)
        if isinstance(frame, InterruptionFrame):
            self._interrupted = True
            self._playing = None
            if direction is FrameDirection.DOWNSTREAM and self.goodbye_audio_context is not None:
                # A carrier clear would discard even the protected audio already sent to Plivo.
                return
        if isinstance(frame, BotStartedSpeakingFrame):
            self.session.bot_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self.session.bot_speaking = False
        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, AcknowledgementFrame):
            await self._play_ack(frame)
            return
        if (
            isinstance(frame, AggregatedTextFrame)
            and frame.will_be_spoken
            and frame.text_type == GOODBYE_MARK
        ):
            self.goodbye_audio_context = frame.context_id
        if isinstance(frame, AggregatedTextFrame) and frame.text_type == WAIT_PROMPT_MARK:
            self.wait_audio_context = frame.context_id
        if isinstance(frame, TTSAudioRawFrame):
            if self.session.end_reason is not None:
                if (
                    self.goodbye_audio_context is None
                    or frame.context_id != self.goodbye_audio_context
                ):
                    return
                self.goodbye_has_audio = True
                self.goodbye_audio_seconds += frame.num_frames / frame.sample_rate
            await self._drain_ack()
            waiting_audio = (
                self.wait_audio_context is not None and frame.context_id == self.wait_audio_context
            )
            if not waiting_audio and self.session.end_reason is None:
                if self.last_rp_turn != self.session.turn:
                    self._log_first_audio()
                self.last_rp_turn = self.session.turn
        if (
            isinstance(frame, TTSStoppedFrame)
            and self.goodbye_has_audio
            and frame.context_id == self.goodbye_audio_context
        ):
            self.goodbye_has_audio = False
            tail = TTSAudioRawFrame(
                b"\x00" * (MEDIA_SAMPLE_RATE * GOODBYE_TAIL_MS // 1000 * PCM_SAMPLE_WIDTH),
                MEDIA_SAMPLE_RATE,
                1,
                context_id=frame.context_id,
            )
            tail.interruptible = False
            await self.push_frame(tail)
            await self.push_frame(frame, direction)
            mark = self.media.mark(GOODBYE_MARK)
            mark.interruptible = False
            await self.push_frame(mark)
            self.goodbye_queued.set()
            return
        await self.push_frame(frame, direction)

    def _log_first_audio(self) -> None:
        now = monotonic()
        if self.last_rp_turn < 0:
            answered = self.session.attempt.answered_at
            waited = (
                (datetime.now(UTC) - answered).total_seconds()
                if answered
                else now - self.first_audio
            )
            logger.info(
                "greeting_audio",
                extra={
                    "attempt_id": str(self.session.attempt.id),
                    "latency_ms": round(waited * 1000),
                },
            )
        if self.utterance_end is not None:
            logger.info(
                "turn_first_audio",
                extra={
                    "attempt_id": str(self.session.attempt.id),
                    "latency_ms": round((now - self.utterance_end) * 1000),
                },
            )

    async def _play_ack(self, frame: AcknowledgementFrame) -> None:
        if (
            self.last_ack_turn == frame.turn
            or self.last_rp_turn == frame.turn
            or not self.session.waiting_for_reply(frame.turn)
        ):
            logger.info("acknowledgement_skipped")
            return
        self._interrupted = False
        self.last_ack_turn = frame.turn
        name = f"frontdesk-ack-{frame.turn}"
        self._playing = (name, frame.clip, frame.turn)
        audio = frame.clip.audio()
        await self.push_frame(OutputAudioRawFrame(audio, MEDIA_SAMPLE_RATE, 1))
        await self.push_frame(self.media.mark(name))

    async def _drain_ack(self) -> None:
        active, self._playing = self._playing, None
        if active is None:
            return
        name, clip, turn = active
        played = await self.media.played(name, ACK_MAX_SECONDS)
        if played and not self._interrupted and turn == self.session.turn:
            await self.session.record("agent", clip.text)
        elif not played and not self._interrupted:
            # Clear the clip before any definitive response is sent on this queue.
            await self.push_frame(InterruptionFrame())
            logger.info("acknowledgement_playback_timeout")
