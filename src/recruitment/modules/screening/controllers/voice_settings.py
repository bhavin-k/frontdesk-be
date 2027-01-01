from fastapi import Response

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.modules.screening.controllers.outreach import config
from recruitment.modules.screening.schemas.voice_settings import (
    ProviderKey,
    VoiceChoice,
    VoiceLanguage,
    VoiceProvider,
)
from recruitment.modules.screening.services import voice_settings


def read(hr: HR, feature: Feature) -> Row:
    return dict(voice_settings.request(config(feature), "GET", hr.tenant_id).json())


def voices(provider: VoiceProvider, hr: HR, feature: Feature) -> list[Row]:
    return list(
        voice_settings.request(config(feature), "GET", hr.tenant_id, f"/{provider}/voices").json()
    )


def sample(
    provider: VoiceProvider, voice: str, language: VoiceLanguage, hr: HR, feature: Feature
) -> Response:
    audio = voice_settings.request(
        config(feature),
        "GET",
        hr.tenant_id,
        f"/{provider}/sample",
        params={"voice": voice, "language": language},
    )
    return Response(audio.content, media_type="audio/wav")


def choose(payload: VoiceChoice, hr: HR, feature: Feature) -> Row:
    return voice_settings.choose(feature.database, config(feature), hr, payload)


def save_key(payload: ProviderKey, hr: HR, feature: Feature) -> Row:
    return voice_settings.save_key(
        feature.database, config(feature), hr, payload.provider, payload.api_key.get_secret_value()
    )


def delete_key(provider: VoiceProvider, hr: HR, feature: Feature) -> Row:
    return voice_settings.delete_key(feature.database, config(feature), hr, provider)
