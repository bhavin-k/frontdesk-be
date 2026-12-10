"""Describe the models each provider adapter can run for each pipeline stage."""

from typing import Literal

from voice_agent.adapters.voices import TTS_MODELS
from voice_agent.core.config import RP_MODEL, ProviderName, ReasoningEffort

type Stage = Literal["stt", "rp", "tts", "frp", "grader"]
STAGES: tuple[Stage, ...] = ("stt", "rp", "tts", "frp", "grader")
RP_MODELS = frozenset({RP_MODEL, "sarvam-105b", "glm5.3", "gemma4"})
FRP_MODELS = frozenset({"sarvam-105b", "gemma4", "glm5.3-flash"})
STT_MODELS = ("saaras:v4", "saaras:v3-realtime")
OPENAI_RP_MODELS = ("gpt-6-luna", "gpt-6.1-sol", "gpt-6.2-sol")
STAGE_MODELS: dict[ProviderName, dict[Stage, tuple[str, ...]]] = {
    "sarvam": {
        "stt": STT_MODELS,
        "rp": tuple(sorted(RP_MODELS)),
        "tts": TTS_MODELS["sarvam"],
        "frp": tuple(sorted(FRP_MODELS)),
        "grader": ("sarvam-105b", "gemma4", "glm5.3", "glm5.3-flash"),
    },
    "openai": {
        "stt": ("gpt-live-transcribe", "gpt-realtime-whisper", "gpt-transcribe"),
        "rp": OPENAI_RP_MODELS,
        "tts": TTS_MODELS["openai"],
        "frp": OPENAI_RP_MODELS,
        "grader": (*OPENAI_RP_MODELS, "gpt-6.2-astra"),
    },
    "cartesia": {"stt": ("ink-2", "ink-whisper"), "tts": TTS_MODELS["cartesia"]},
}

# Model listings don't expose accepted effort values, so use published capabilities for validation.
REASONING_OPTIONS: dict[str, tuple[ReasoningEffort, ...]] = {
    "sarvam-105b": ("none", "low", "medium", "high", "max"),
    "glm5.3": ("low", "high", "max"),
    "glm5.3-flash": ("low", "high", "max"),
    "gemma4": ("low", "high", "max"),
    "gpt-6-luna": ("none", "low", "medium", "high", "xhigh", "max"),
    "gpt-6.1-sol": ("none", "low", "medium", "high", "xhigh", "max"),
    "gpt-6.2-sol": ("low", "medium", "high", "xhigh", "max"),
    "gpt-6.2-astra": ("low", "medium", "high", "xhigh", "max"),
}
