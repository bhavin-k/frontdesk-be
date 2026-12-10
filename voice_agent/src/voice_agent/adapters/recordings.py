"""Collect both call tracks and write a local WAV for an opted-in test."""

import asyncio
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor

from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.core.config import SERVICE_ROOT

RECORDINGS_DIR = SERVICE_ROOT / "var" / "recordings"
RECORDINGS_BUCKET = "voice-recordings"
RECORDING_MIME = "audio/wav"
CHANNELS = 2
SAMPLE_WIDTH = 2


@dataclass(frozen=True, slots=True)
class RecordingAsset:
    """The file and integrity metadata used by the existing assets table."""

    path: Path
    byte_length: int
    sha256: bytes


class LocalRecording:
    """Record the caller on the left channel and the agent on the right."""

    def __init__(self) -> None:
        self.buffer = AudioBufferProcessor(sample_rate=MEDIA_SAMPLE_RATE, num_channels=CHANNELS)
        self._pcm = b""
        self._discarded = False
        self._confirmed = False
        self.buffer.add_event_handler("on_audio_data", self._capture)

    async def start(self) -> None:
        """Buffer an opted-in call from its first media frames."""
        start: Callable[[], Awaitable[None]] = self.buffer.start_recording
        await start()

    def confirm_consent(self) -> None:
        """Allow the buffered audio to be saved after spoken consent."""
        self._confirmed = not self._discarded

    async def discard(self) -> None:
        """Stop capture and discard audio when spoken consent is absent or withdrawn."""
        self._discarded = True
        self._confirmed = False
        self._pcm = b""
        stop: Callable[[], Awaitable[None]] = self.buffer.stop_recording
        await stop()

    async def _capture(
        self, _processor: AudioBufferProcessor, audio: bytes, _rate: int, _channels: int
    ) -> None:
        if not self._discarded:
            self._pcm = audio

    async def save(self, attempt_id: UUID) -> RecordingAsset | None:
        """Publish a complete WAV after the pipeline has flushed the audio."""
        if self._confirmed and self._pcm:
            return await asyncio.to_thread(self._write, attempt_id)
        return None

    def _write(self, attempt_id: UUID) -> RecordingAsset:
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        path = RECORDINGS_DIR / f"{attempt_id}.wav"
        temporary_path = None
        try:
            with NamedTemporaryFile(dir=RECORDINGS_DIR, suffix=".tmp", delete=False) as temporary:
                temporary_path = Path(temporary.name)
                with wave.open(temporary, "wb") as output:
                    output.setparams((CHANNELS, SAMPLE_WIDTH, MEDIA_SAMPLE_RATE, 0, "NONE", ""))
                    output.writeframes(self._pcm)
            temporary_path.replace(path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        with path.open("rb") as saved:
            checksum = file_digest(saved, "sha256").digest()
        return RecordingAsset(path, path.stat().st_size, checksum)
