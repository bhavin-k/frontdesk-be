"""Reviewed audio bundles and a non-blocking wait acknowledgement."""

import asyncio
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, Protocol

from pydantic import Field

from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.core.config import TTS_MODEL, ProviderName
from voice_agent.modules.screening.contracts import Contract, Language, ShortText

ACK_DELAY_SECONDS = 0.35
ACK_MAX_SECONDS = 1.2
MAX_PCM_BYTES = int(MEDIA_SAMPLE_RATE * 2 * ACK_MAX_SECONDS)
BUNDLE_VERSION_LENGTH = 16
LOWER_HEX_DIGITS = frozenset("0123456789abcdef")
INTERNAL_ENGLISH_WORDS = {"save", "saved", "saves", "saving", "stored", "tool"}
INTERNAL_HINDI_TERMS = ("सहेज", "सेव")
type AcknowledgementTool = Literal["save_screening_answer", "resolve_screening_question"]


def _mentions_internal_operations(text: str) -> bool:
    """Check generated or stored filler clips before exposing them to the caller."""
    words = "".join(
        char if char.isalnum() or char == "_" else " " for char in text.casefold()
    ).split()
    return not INTERNAL_ENGLISH_WORDS.isdisjoint(words) or any(
        term in text for term in INTERNAL_HINDI_TERMS
    )


class Phrase(Contract):
    """One candidate-facing acknowledgement proposed for review."""

    tool: AcknowledgementTool
    language: Language
    text: ShortText


class PhraseDraft(Contract):
    """The complete reviewed phrase payload."""

    phrases: list[Phrase] = Field(min_length=2, max_length=12)


class ProposedPhrases(Contract):
    """Require each locale in the provider's structured response."""

    english: list[ShortText] = Field(min_length=2, max_length=6)
    hindi: list[ShortText] = Field(min_length=2, max_length=6)

    def for_tool(self, tool: AcknowledgementTool) -> PhraseDraft:
        """Build the existing review payload with service-assigned locale tags."""
        return PhraseDraft(
            phrases=[
                *[Phrase(tool=tool, language="en-IN", text=text) for text in self.english],
                *[Phrase(tool=tool, language="hi-IN", text=text) for text in self.hindi],
            ]
        )


class Clip(Phrase):
    """A prebuilt PCM clip and its displayed transcript text."""

    pcm: str

    def audio(self) -> bytes:
        """Validate cached bytes before they enter the pipeline."""
        raw = b64decode(self.pcm, validate=True)
        if not raw or len(raw) > MAX_PCM_BYTES or len(raw) % 2:
            raise ValueError("Acknowledgement audio must be a short 8 kHz PCM clip.")
        return raw


class Bundle(Contract):
    """An immutable acknowledgement version pinned by a fixture."""

    voice: str
    tts_model: str = TTS_MODEL
    tts_provider: ProviderName = "sarvam"
    pace: float = 1.0
    clips: list[Clip] = Field(min_length=2, max_length=12)

    def choose(
        self, language: Language, turn: int, *, tool: AcknowledgementTool | None = None
    ) -> Clip | None:
        """Rotate approved phrases for a locale and optional tool."""
        choices = [
            clip
            for clip in self.clips
            if clip.language == language
            and (tool is None or clip.tool == tool)
            and not _mentions_internal_operations(clip.text)
        ]
        return choices[turn % len(choices)] if choices else None


class TTS(Protocol):
    async def synthesize(self, text: str, language: str, voice: str) -> bytes: ...


async def publish(
    directory: Path,
    draft: PhraseDraft,
    voice: str,
    tts: TTS,
    *,
    tts_model: str = TTS_MODEL,
    tts_provider: ProviderName = "sarvam",
    pace: float = 1.0,
) -> str:
    """Build a verified version and atomically activate it after approval."""
    if {p.language for p in draft.phrases} != {"en-IN", "hi-IN"}:
        raise ValueError("Provide approved phrases in English and Hindi.")
    clips: list[Clip] = []
    for phrase in draft.phrases:
        if len(phrase.text.split()) > 5 or any(c.isdigit() for c in phrase.text):
            raise ValueError("An acknowledgement should contain at most five words and no numbers.")
        if _mentions_internal_operations(phrase.text):
            raise ValueError("Acknowledgements must sound natural and omit internal operations.")
        raw = await tts.synthesize(phrase.text, phrase.language, voice)
        clip = Clip(**phrase.model_dump(), pcm=b64encode(raw).decode("ascii"))
        clip.audio()
        clips.append(clip)
    content = Bundle(
        voice=voice, tts_model=tts_model, tts_provider=tts_provider, pace=pace, clips=clips
    ).model_dump_json()
    version = sha256(content.encode()).hexdigest()[:BUNDLE_VERSION_LENGTH]
    directory.mkdir(parents=True, exist_ok=True)
    atomic_text(directory / f"{version}.json", content)
    atomic_text(directory / "active", version)
    return version


def atomic_text(target: Path, value: str) -> None:
    """Write via a sibling temporary file so readers see a complete version."""
    with NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8", delete=False) as temp:
        temp.write(value)
        name = Path(temp.name)
    try:
        name.replace(target)
    finally:
        name.unlink(missing_ok=True)


def load_bundle(directory: Path, version: str | None) -> Bundle | None:
    """Load the version frozen for a call, if an approved bundle was selected."""
    if version is None:
        return None
    if len(version) != BUNDLE_VERSION_LENGTH or not LOWER_HEX_DIGITS.issuperset(version):
        raise ValueError("Invalid acknowledgement version.")
    raw = (directory / f"{version}.json").read_bytes()
    if sha256(raw).hexdigest()[:BUNDLE_VERSION_LENGTH] != version:
        raise ValueError("Acknowledgement bundle does not match its frozen version.")
    bundle = Bundle.model_validate_json(raw)
    for clip in bundle.clips:
        clip.audio()
    return bundle


async def with_acknowledgement[T](
    work: Awaitable[T],
    acknowledge: Callable[[], Awaitable[None]],
    *,
    delay: float = ACK_DELAY_SECONDS,
) -> T:
    """Start the tool now and emit at most one acknowledgement while it waits."""

    async def delayed() -> None:
        await asyncio.sleep(delay)
        await acknowledge()

    reminder = asyncio.create_task(delayed())
    try:
        return await work
    finally:
        reminder.cancel()
        with suppress(asyncio.CancelledError):
            await reminder
