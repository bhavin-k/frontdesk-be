"""Select Pipecat services from each independently pinned provider and model."""

from typing import Any

from pipecat.services.cartesia.stt import CartesiaSTTService
from pipecat.services.cartesia.tts import CartesiaTTSService, GenerationConfig
from pipecat.services.llm_service import LLMService
from pipecat.services.openai.responses.llm import (
    OpenAIResponsesHttpLLMService,
    OpenAIResponsesReasoningConfig,
)
from pipecat.services.openai.stt import OpenAIRealtimeSTTService
from pipecat.services.openai.tts import OpenAITTSService
from pipecat.services.sarvam.stt import SarvamRealtimeSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.services.stt_service import STTService
from pipecat.services.tts_service import TextAggregationMode, TTSService
from pipecat.transcriptions.language import Language

from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.adapters.sarvam_live import SarvamScreeningLLMService
from voice_agent.core.config import TTS_MODEL
from voice_agent.modules.screening.contracts import FrozenConfig

# Upsampling phone audio first makes Sarvam miss short replies such as "Move on".
INPUT_SAMPLE_RATE = MEDIA_SAMPLE_RATE
SARVAM_SPEECH_THRESHOLD = 0.4
TTS_MIN_BUFFER_CHARACTERS = 30
TTS_MAX_CHUNK_CHARACTERS = 250
SARVAM_BILINGUAL_VOICE = "shubh_enhi_ads"


def build_stt(
    config: FrozenConfig, key: str, language: Language, *, auto_detect: bool = False
) -> STTService:
    """Select a streaming transcription adapter while preserving the local VAD."""
    model = config.models["stt"]
    if config.stt_provider == "cartesia":
        return CartesiaSTTService(
            api_key=key,
            sample_rate=INPUT_SAMPLE_RATE,
            settings=CartesiaSTTService.Settings(model=model, language=language),
        )
    if config.stt_provider == "openai":
        return OpenAIRealtimeSTTService(
            api_key=key,
            settings=OpenAIRealtimeSTTService.Settings(model=model, language=language),
        )
    return SarvamRealtimeSTTService(
        api_key=key,
        sample_rate=INPUT_SAMPLE_RATE,
        endpointing="vad",
        settings=SarvamRealtimeSTTService.Settings(
            model=model,
            language=None if auto_detect else language,
            stream_type="fast",
            mode="codemix",
            threshold=SARVAM_SPEECH_THRESHOLD,
        ),
    )


def build_rp(config: FrozenConfig, key: str, prompt: str) -> LLMService[Any]:
    """Create a tool-capable live response adapter for the selected model."""
    model = config.models["rp"]
    if config.rp_provider == "openai":
        return OpenAIResponsesHttpLLMService(
            api_key=key,
            settings=OpenAIResponsesHttpLLMService.Settings(
                model=model,
                system_instruction=prompt,
                max_completion_tokens=2048,
                use_provider_thinking_default=True,
                reasoning=OpenAIResponsesReasoningConfig(effort=config.rp_reasoning)
                if config.rp_reasoning is not None
                else None,
            ),
        )
    return SarvamScreeningLLMService(
        api_key=key,
        settings=SarvamScreeningLLMService.Settings(
            model=model,
            system_instruction=prompt,
            max_tokens=2048,
            extra={"extra_body": {"reasoning_effort": config.rp_reasoning}}
            if config.rp_reasoning is not None
            else {},
        ),
    )


def live_tts_voice(config: FrozenConfig, language: Language) -> str:
    """Use a bilingual Sarvam voice when the selected persona cannot speak the active language."""
    if config.tts_provider == "sarvam" and config.models["tts"] == TTS_MODEL:
        voice_language = config.voice.split("_", 2)[1:2]
        if voice_language and voice_language[0] not in {"enhi", language.value.split("-")[0]}:
            return SARVAM_BILINGUAL_VOICE
    return config.voice


def build_tts(config: FrozenConfig, key: str, language: Language) -> TTSService:
    """Create the selected speech adapter with a model-specific speaking pace."""
    model = config.models["tts"]
    if config.tts_provider == "openai":
        return OpenAITTSService(
            api_key=key,
            sample_rate=24000,
            settings=OpenAITTSService.Settings(
                model=model, voice=config.voice, speed=config.tts_pace
            ),
        )
    if config.tts_provider == "cartesia":
        return CartesiaTTSService(
            api_key=key,
            sample_rate=MEDIA_SAMPLE_RATE,
            settings=CartesiaTTSService.Settings(
                model=model,
                voice=config.voice,
                language=language,
                generation_config=GenerationConfig(speed=config.tts_pace),
            ),
        )
    return SarvamTTSService(
        api_key=key,
        sample_rate=MEDIA_SAMPLE_RATE,
        text_aggregation_mode=TextAggregationMode.SENTENCE,
        settings=SarvamTTSService.Settings(
            model=model,
            voice=live_tts_voice(config, language),
            language=language,
            pace=config.tts_pace,
            min_buffer_size=TTS_MIN_BUFFER_CHARACTERS,
            max_chunk_length=TTS_MAX_CHUNK_CHARACTERS,
        ),
    )
