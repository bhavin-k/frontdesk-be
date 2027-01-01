"""Discover model-specific voice IDs through provider catalogues."""

from importlib.resources import files
from urllib.parse import quote

import httpx
from pipecat.audio.utils import create_stream_resampler
from pydantic import BaseModel, Field, TypeAdapter

from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.core.config import ProviderName

TTS_MODELS: dict[ProviderName, tuple[str, ...]] = {
    "sarvam": ("bulbul:v4-flash", "bulbul:v3"),
    "openai": ("gpt-4o-mini-tts",),
    "cartesia": ("sonic-3.6", "sonic-3"),
}
CARTESIA_VERSION = "2026-03-01"
OPENAI_VOICES = (
    "alloy",
    "ash",
    "ballad",
    "cedar",
    "coral",
    "echo",
    "fable",
    "marin",
    "nova",
    "onyx",
    "sage",
    "shimmer",
    "verse",
)
BULBUL_V3_VOICES = (
    "shubh",
    "aditya",
    "ritu",
    "priya",
    "neha",
    "rahul",
    "pooja",
    "rohan",
    "simran",
    "kavya",
    "amit",
    "dev",
    "ishita",
    "shreya",
    "ratan",
    "varun",
    "manan",
    "sumit",
    "roopa",
    "kabir",
    "aayan",
    "ashutosh",
    "advait",
    "anand",
    "tanya",
    "tarun",
    "sunny",
    "mani",
    "gokul",
    "vijay",
    "shruti",
    "suhani",
    "mohit",
    "kavitha",
    "rehan",
    "soham",
    "rupali",
)


class VoiceOption(BaseModel):
    """Public metadata needed to choose a speaker."""

    id: str = Field(min_length=1)
    name: str
    language: str | None = None
    gender: str | None = None


class VoicePage(BaseModel):
    """A provider voice list with optional pagination."""

    data: list[VoiceOption]
    has_more: bool = False


def built_in_voices(provider: ProviderName, model: str) -> tuple[str, ...]:
    """Use the model-specific lists published by Sarvam and OpenAI."""
    if provider == "openai":
        return OPENAI_VOICES
    if model == "bulbul:v3":
        return BULBUL_V3_VOICES
    source = files("voice_agent.adapters").joinpath("bulbul_v4_voices.txt")
    return tuple(
        line
        for line in source.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )


def cartesia_headers(key: str) -> dict[str, str]:
    """Authenticate using the versioned Cartesia API."""
    return {"Authorization": f"Bearer {key}", "Cartesia-Version": CARTESIA_VERSION}


async def check_voice(
    client: httpx.AsyncClient, provider: ProviderName, model: str, key: str, voice: str
) -> None:
    """Verify the selected voice and key before storing the configuration."""
    if provider == "cartesia":
        response = await client.get(
            f"https://api.cartesia.ai/voices/{quote(voice, safe='')}", headers=cartesia_headers(key)
        )
        response.raise_for_status()
        VoiceOption.model_validate_json(response.content)
        return
    if provider == "openai":
        response = await client.get(
            f"https://api.openai.com/v1/models/{model}", headers={"Authorization": f"Bearer {key}"}
        )
        response.raise_for_status()
    if voice not in built_in_voices(provider, model):
        raise ValueError("Choose a voice from the selected model's catalogue.")


async def list_voices(
    client: httpx.AsyncClient,
    provider: ProviderName,
    model: str,
    key: str,
    limit: int,
    cursor: str | None,
    *,
    language: str | None = None,
) -> tuple[list[VoiceOption], str | None]:
    """Return live Cartesia voices or the documented built-in speaker lists."""
    if provider != "cartesia":
        names = built_in_voices(provider, model)
        if provider == "openai":
            await check_voice(client, provider, model, key, names[0])
        return [
            VoiceOption(id=name, name=name, language=name.split("_")[1] if "_" in name else None)
            for name in names
        ], None
    params = {"limit": str(limit)}
    if cursor:
        params["starting_after"] = cursor
    if language:
        params["language"] = language
    response = await client.get(
        "https://api.cartesia.ai/voices", headers=cartesia_headers(key), params=params
    )
    response.raise_for_status()
    raw = response.json()
    page = (
        VoicePage(
            data=TypeAdapter(list[VoiceOption]).validate_python(raw), has_more=len(raw) == limit
        )
        if isinstance(raw, list)
        else VoicePage.model_validate(raw)
    )
    return page.data, page.data[-1].id if page.has_more and page.data else None


class ExternalSpeech:
    """Synthesize reviewed cache clips with the same selected voice and rate."""

    def __init__(
        self, client: httpx.AsyncClient, provider: ProviderName, key: str, model: str, pace: float
    ) -> None:
        self.client, self.provider, self.key, self.model, self.pace = (
            client,
            provider,
            key,
            model,
            pace,
        )

    async def synthesize(self, text: str, language: str, voice: str) -> bytes:
        """Return the same 8 kHz mono PCM expected by the call pipeline."""
        if self.provider == "cartesia":
            response = await self.client.post(
                "https://api.cartesia.ai/tts/bytes",
                headers=cartesia_headers(self.key),
                json={
                    "model_id": self.model,
                    "transcript": text,
                    "voice": {"mode": "id", "id": voice},
                    "language": language.split("-")[0],
                    "output_format": {
                        "container": "raw",
                        "encoding": "pcm_s16le",
                        "sample_rate": MEDIA_SAMPLE_RATE,
                    },
                    "generation_config": {"speed": self.pace},
                },
            )
            response.raise_for_status()
            return response.content
        response = await self.client.post(
            "https://api.openai.com/v1/audio/speech",
            headers={"Authorization": f"Bearer {self.key}"},
            json={
                "model": self.model,
                "input": text,
                "voice": voice,
                "speed": self.pace,
                "response_format": "pcm",
            },
        )
        response.raise_for_status()
        resampler = create_stream_resampler()
        return (
            await resampler.resample(response.content, 24000, MEDIA_SAMPLE_RATE)
            + await resampler.flush()
        )
