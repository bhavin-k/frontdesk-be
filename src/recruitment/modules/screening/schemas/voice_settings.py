from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

type VoiceProvider = Literal["sarvam", "openai", "cartesia"]
type VoiceLanguage = Literal["en-IN", "hi-IN"]


class VoiceChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: VoiceProvider
    voice: str = Field(min_length=1, max_length=128)
    languages: list[VoiceLanguage] = Field(min_length=1, max_length=2)
    listening_model: str = Field(min_length=1, max_length=64)
    thinking_model: str = Field(min_length=1, max_length=64)


class ProviderKey(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    provider: VoiceProvider
    api_key: SecretStr = Field(min_length=16, max_length=512)
