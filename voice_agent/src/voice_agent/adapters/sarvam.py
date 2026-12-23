"""Sarvam structured output and offline TTS operations."""

from base64 import b64decode
from io import BytesIO
from json import dumps
from time import monotonic
from typing import TypeVar
from wave import open as open_wave

import httpx
from pydantic import BaseModel, Field

from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.core.config import TTS_MODEL, ReasoningEffort
from voice_agent.modules.screening.contracts import ProposedGrades
from voice_agent.modules.screening.trace import PRICE_DATE, sarvam_llm_cost

T = TypeVar("T", bound=BaseModel)
STRUCTURED_TIMEOUT_SECONDS = 35.0
GRADING_TIMEOUT_SECONDS = 60.0


class StructuredChoice(BaseModel):
    """Text produced by one non-streaming chat completion."""

    class Message(BaseModel):
        content: str

    message: Message


class StructuredResponse(BaseModel):
    choices: list[StructuredChoice] = Field(min_length=1)
    usage: dict[str, object] | None = None


class SpeechResponse(BaseModel):
    audios: list[str] = Field(min_length=1, max_length=1)


class ChatModel(BaseModel):
    """A model returned by the authenticated Sarvam catalogue."""

    id: str
    access: str | None = None


class ChatCatalogue(BaseModel):
    data: list[ChatModel]


class Sarvam:
    """Use typed JSON generation for work outside the live audio path."""

    def __init__(
        self, key: str, client: httpx.AsyncClient, tts_model: str = TTS_MODEL, pace: float = 1.0
    ) -> None:
        self.client = client
        self.headers = {"api-subscription-key": key}
        self.tts_model = tts_model
        self.pace = pace

    async def list_models(self) -> list[ChatModel]:
        """Retrieve the chat model catalogue for the supplied credential."""
        response = await self.client.get("https://api.sarvam.ai/v2/models", headers=self.headers)
        response.raise_for_status()
        return ChatCatalogue.model_validate_json(response.content).data

    async def generate(
        self,
        model: str,
        prompt: str,
        data: object,
        result: type[T],
        *,
        reasoning: ReasoningEffort | None = None,
    ) -> T:
        """Request structured output and validate it before use."""
        parsed, _ = await self._generate(model, prompt, data, result, reasoning=reasoning)
        return parsed

    async def _generate(
        self,
        model: str,
        prompt: str,
        data: object,
        result: type[T],
        *,
        reasoning: ReasoningEffort | None,
        careful: bool = False,
    ) -> tuple[T, dict[str, object]]:
        started = monotonic()
        response = await self.client.post(
            "https://api.sarvam.ai/v2/chat/completions",
            headers=self.headers,
            timeout=GRADING_TIMEOUT_SECONDS if careful else STRUCTURED_TIMEOUT_SECONDS,
            json={
                "model": model,
                **({"reasoning_effort": reasoning} if reasoning is not None else {}),
                "max_tokens": 8192 if careful else 4096,
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": dumps(data, ensure_ascii=False)},
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": result.__name__, "schema": result.model_json_schema()},
                },
            },
        )
        response.raise_for_status()
        body = StructuredResponse.model_validate_json(response.content)
        trace: dict[str, object] = {
            "model": model,
            "provider": "sarvam",
            "reasoning_effort": reasoning,
            "latency_ms": round((monotonic() - started) * 1000),
        }
        if request_id := response.headers.get("x-request-id"):
            trace["provider_request_id"] = request_id
        if body.usage is not None:
            usage = {
                key: value
                for key, value in body.usage.items()
                if key in ("prompt_tokens", "completion_tokens", "total_tokens")
                and isinstance(value, int)
            }
            details = body.usage.get("prompt_tokens_details")
            if isinstance(details, dict) and isinstance(
                cached := details.get("cached_tokens"), int
            ):
                usage["cache_read_input_tokens"] = cached
            details = body.usage.get("completion_tokens_details")
            if isinstance(details, dict) and isinstance(
                count := details.get("reasoning_tokens"), int
            ):
                usage["reasoning_tokens"] = count
            trace["usage"] = usage
            trace["estimated_inr"] = sarvam_llm_cost(model, usage)
            trace["rate_date"] = PRICE_DATE
        return result.model_validate_json(body.choices[0].message.content), trace

    async def propose(
        self, model: str, prompt: str, data: object, *, reasoning: ReasoningEffort | None = None
    ) -> tuple[ProposedGrades, dict[str, object]]:
        """Implement the post-call grading provider boundary."""
        return await self._generate(
            model, prompt, data, ProposedGrades, reasoning=reasoning, careful=True
        )

    async def synthesize(self, text: str, language: str, voice: str) -> bytes:
        """Render a single local acknowledgement as 8 kHz mono PCM."""
        response = await self.client.post(
            "https://api.sarvam.ai/text-to-speech",
            headers=self.headers,
            json={
                "text": text,
                "target_language_code": language,
                "speaker": voice,
                "model": self.tts_model,
                "pace": self.pace,
                "speech_sample_rate": MEDIA_SAMPLE_RATE,
                "output_audio_codec": "wav",
            },
        )
        response.raise_for_status()
        sample = SpeechResponse.model_validate_json(response.content).audios[0]
        with open_wave(BytesIO(b64decode(sample, validate=True))) as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (
                1,
                2,
                MEDIA_SAMPLE_RATE,
            ):
                raise ValueError("Unexpected acknowledgement audio format.")
            return bytes(audio.readframes(audio.getnframes()))
