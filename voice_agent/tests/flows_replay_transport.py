"""In-process Pipecat transport for text and synthetic speech replays."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime

import pytest
from fastapi import WebSocket
from pipecat.audio.utils import create_file_resampler
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    LLMContextUserTurnFrame,
    LLMMessagesAppendFrame,
    TTSAudioRawFrame,
)
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.workers.runner import WorkerRunner
from starlette.types import Message

from voice_agent.adapters.pipecat_services import INPUT_SAMPLE_RATE
from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.modules.screening.session import ScreeningSession
from voice_agent.modules.screening_flows import pipeline

logger = logging.getLogger(__name__)
TURN_TIMEOUT = 12
AUDIO_FRAME_SECONDS = 0.02


class TextTTS(TTSService):
    """Use a short audio frame so production playback and transcript callbacks still run."""

    async def run_tts(self, text: str, context_id: str) -> AsyncIterator[TTSAudioRawFrame]:
        yield TTSAudioRawFrame(
            b"\x01\x00" * (self.sample_rate // 50), self.sample_rate, 1, context_id
        )


class TextInput(FrameProcessor):
    """Pass transcript frames through the speech recognizer's pipeline slot."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class TextCaller:
    """Drive the pipeline starting at the finalized transcript frame boundary."""

    def __init__(self, session: ScreeningSession, worker: PipelineWorker) -> None:
        self.session, self.worker = session, worker
        self.heard: asyncio.Queue[str] = asyncio.Queue()

    async def hear(self) -> str:
        async with asyncio.timeout(TURN_TIMEOUT):
            return await self.heard.get()

    async def say(self, text: str, *, wait_for_speech: bool = True) -> str:
        logger.info("Candidate | %s", text)
        turn = self.session.turn + 1
        await self.worker.queue_frame(LLMContextUserTurnFrame(text, datetime.now(UTC).isoformat()))
        await self.worker.queue_frame(
            LLMMessagesAppendFrame([{"role": "user", "content": text}], run_llm=True)
        )
        if wait_for_speech:
            return await self.hear()
        async with asyncio.timeout(TURN_TIMEOUT):
            while True:
                await asyncio.sleep(0.10)
                if self.session.end_reason is not None:
                    break
                if (
                    self.session.turn == turn
                    and not self.session.response_pending
                    and not self.session.tool_pending
                    and not self.session.bot_speaking
                ):
                    break
        try:
            return await asyncio.wait_for(self.heard.get(), 0.5)
        except TimeoutError:
            return ""

    async def say_clip(self, clip: bytes) -> str:
        """Play synthetic caller speech into the live transcription path in real time."""
        samples = await create_file_resampler().resample(clip, MEDIA_SAMPLE_RATE, INPUT_SAMPLE_RATE)
        frame_bytes = round(INPUT_SAMPLE_RATE * AUDIO_FRAME_SECONDS) * 2
        padded = samples + bytes(INPUT_SAMPLE_RATE * 4)
        for offset in range(0, len(padded), frame_bytes):
            await self.worker.queue_frame(
                InputAudioRawFrame(padded[offset : offset + frame_bytes], INPUT_SAMPLE_RATE, 1)
            )
            await asyncio.sleep(AUDIO_FRAME_SECONDS)
        return await self.hear()


@asynccontextmanager
async def open_text_call(
    session: ScreeningSession,
    key: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    speech_keys: tuple[str, str] | None = None,
) -> AsyncIterator[tuple[TextCaller, asyncio.Task[str]]]:
    incoming: asyncio.Queue[Message] = asyncio.Queue()
    worker_ready: asyncio.Queue[PipelineWorker] = asyncio.Queue()
    carrier_end = asyncio.Event()
    original_register = WorkerRunner.add_workers
    original_record = session.record

    async def register(runner: WorkerRunner, *workers: PipelineWorker) -> None:
        await original_register(runner, *workers)
        worker_ready.put_nowait(workers[0])

    async def send(message: Message) -> None:
        if message["type"] == "websocket.send":
            payload = json.loads(message["text"])
            if payload["event"] == "checkpoint":
                incoming.put_nowait(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps({**payload, "event": "playedStream"}),
                    }
                )

    async def record(speaker, value, *, interrupted=False) -> None:
        await original_record(speaker, value, interrupted=interrupted)
        if speaker == "agent" and value.strip() and not interrupted:
            logger.info("Agent | %s", value)
            caller.heard.put_nowait(value)

    async def hangup() -> None:
        return

    monkeypatch.setattr(WorkerRunner, "add_workers", register)
    monkeypatch.setattr(session, "record", record)
    if speech_keys is None:
        monkeypatch.setattr(pipeline, "build_stt", lambda *args, **kwargs: TextInput())
        monkeypatch.setattr(
            pipeline,
            "build_tts",
            lambda *_: TextTTS(
                sample_rate=8000,
                push_start_frame=True,
                push_stop_frames=True,
                settings=TTSSettings(),
            ),
        )
    incoming.put_nowait({"type": "websocket.connect"})
    socket = WebSocket({"type": "websocket"}, incoming.get, send)
    await socket.accept()
    stt_key, tts_key = speech_keys or ("", "")
    running = asyncio.create_task(
        pipeline.run_flow_call(
            socket,
            session,
            "text-replay",
            key,
            None,
            hangup,
            carrier_end,
            tts_key=tts_key,
            stt_key=stt_key,
        )
    )
    try:
        caller = TextCaller(session, await asyncio.wait_for(worker_ready.get(), TURN_TIMEOUT))
        yield caller, running
    finally:
        carrier_end.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(running, TURN_TIMEOUT)
