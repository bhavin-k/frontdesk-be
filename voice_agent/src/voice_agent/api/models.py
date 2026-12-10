"""Discover provider models and configure the voice worker by stage."""

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import Field, SecretStr, ValidationError

from voice_agent.adapters.provider_models import (
    FRP_MODELS,
    REASONING_OPTIONS,
    RP_MODELS,
    STAGE_MODELS,
    STT_MODELS,
    Stage,
)
from voice_agent.adapters.sarvam import ChatCatalogue, ChatModel, Sarvam
from voice_agent.adapters.voice_settings import VoiceModels, VoiceSettings
from voice_agent.adapters.voices import TTS_MODELS as VOICE_TTS_MODELS
from voice_agent.adapters.voices import VoiceOption, check_voice, list_voices
from voice_agent.api.auth import internal_router
from voice_agent.core.config import RP_MODEL, ProviderName, ReasoningEffort, Settings
from voice_agent.modules.screening.contracts import Contract


class CredentialRequest(Contract):
    """Accept a key without serializing it to a response."""

    api_key: SecretStr = Field(min_length=16, max_length=512)


class ModelCatalogue(Contract):
    """Return the upstream catalogue and the selectable pipeline stages."""

    llms: list[ChatModel]
    frp: list[str]
    rp: list[str]
    stt: tuple[str, ...]
    tts: tuple[str, ...]


class VoicesResponse(Contract):
    provider: ProviderName
    model: str
    voices: list[VoiceOption]
    next_cursor: str | None


class ProviderCatalogue(Contract):
    provider: ProviderName
    stages: dict[Stage, list[str]]
    upstream_models: list[str] | None = None
    reasoning_options: dict[str, tuple[ReasoningEffort, ...]]


def provider_error(error: Exception) -> HTTPException:
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in {
        400,
        401,
        403,
        404,
    }:
        return HTTPException(422, "The provider rejected this credential, model, or voice.")
    if isinstance(error, ValueError) and not isinstance(error, ValidationError):
        return HTTPException(422, str(error))
    return HTTPException(502, "The provider catalogue is unavailable.")


async def catalogue(key: SecretStr, client: httpx.AsyncClient) -> ModelCatalogue:
    """Distinguish models in Sarvam's catalogue from models wired to a stage."""
    try:
        llms = await Sarvam(key.get_secret_value(), client).list_models()
    except httpx.HTTPStatusError as error:
        if error.response.status_code in {401, 403}:
            raise HTTPException(422, "Sarvam rejected the supplied key.") from error
        raise HTTPException(502, "Sarvam model discovery failed.") from error
    except (httpx.RequestError, ValidationError) as error:
        raise HTTPException(502, "Sarvam model discovery failed.") from error
    available = {model.id for model in llms}
    # The conversation model uses the v1 chat endpoint in the Pipecat adapter.
    if RP_MODEL not in available:
        llms.append(ChatModel(id=RP_MODEL))
        available.add(RP_MODEL)
    return ModelCatalogue(
        llms=llms,
        frp=sorted(FRP_MODELS & available),
        rp=sorted(RP_MODELS & available),
        stt=STT_MODELS,
        tts=VOICE_TTS_MODELS["sarvam"],
    )


async def discover_models(
    provider: ProviderName, key: SecretStr, client: httpx.AsyncClient
) -> ProviderCatalogue:
    """Combine authenticated provider models with each adapter's supported stages."""
    options = STAGE_MODELS[provider]
    available = None
    if provider == "sarvam":
        available = {item.id for item in (await catalogue(key, client)).llms}
    elif provider == "openai":
        response = await client.get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
        )
        response.raise_for_status()
        available = {model.id for model in ChatCatalogue.model_validate_json(response.content).data}
    else:
        await list_voices(
            client, provider, VOICE_TTS_MODELS[provider][0], key.get_secret_value(), 1, None
        )
    stages = {
        stage: [
            model
            for model in choices
            if available is None
            or model in available
            or (provider == "sarvam" and stage in {"stt", "tts"})
        ]
        for stage, choices in options.items()
    }
    return ProviderCatalogue(
        provider=provider,
        stages=stages,
        upstream_models=sorted(available) if available is not None else None,
        reasoning_options={
            model: REASONING_OPTIONS[model]
            for model in sorted({model for choices in stages.values() for model in choices})
            if model in REASONING_OPTIONS
        },
    )


def routes(settings: Settings, store: VoiceSettings, client: httpx.AsyncClient) -> APIRouter:
    """Expose current settings, compatibility choices, and credential rotation."""
    router = internal_router(settings)
    if router is None:
        return APIRouter()

    async def current_catalogue() -> ModelCatalogue:
        try:
            key = store.key(await store.read())
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        if key is None:
            raise HTTPException(409, "Configure a Sarvam API key first.")
        return await catalogue(key, client)

    @router.get("/models")
    async def get_models() -> VoiceModels:
        return store.models(await store.read())

    @router.put("/models")
    async def update_models(payload: VoiceModels) -> VoiceModels:
        saved = await store.read()
        stages = payload.stage_providers()
        try:
            for provider in set(stages.values()):
                key = store.key(saved, provider)
                if key is None:
                    raise ValueError(f"Configure the {provider} provider key first.")
                available = (await discover_models(provider, key, client)).stages
                for stage, selected in stages.items():
                    if selected == provider and getattr(payload, stage) not in available.get(
                        stage, []
                    ):
                        raise ValueError(
                            f"The selected {stage} model is unavailable for this API key."
                        )
                if provider == "cartesia" and payload.tts_provider == provider:
                    await check_voice(
                        client, provider, payload.tts, key.get_secret_value(), payload.voice
                    )
        except (httpx.HTTPError, ValueError) as error:
            raise provider_error(error) from error
        await store.save_models(payload)
        return payload

    @router.get("/providers/{provider}/models")
    async def stage_models(provider: ProviderName) -> ProviderCatalogue:
        try:
            key = store.key(await store.read(), provider)
            if key is None:
                raise ValueError(f"Configure the {provider} provider key first.")
            return await discover_models(provider, key, client)
        except (httpx.HTTPError, ValueError) as error:
            raise provider_error(error) from error

    @router.get("/sarvam/models")
    async def list_models() -> ModelCatalogue:
        return await current_catalogue()

    @router.put("/sarvam/credential")
    async def update_credential(payload: CredentialRequest) -> dict[str, bool]:
        await catalogue(payload.api_key, client)
        try:
            await store.save_key(payload.api_key)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {"configured": True}

    @router.get("/tts/models")
    async def tts_models() -> dict[ProviderName, tuple[str, ...]]:
        return VOICE_TTS_MODELS

    @router.get("/tts/{provider}/voices")
    async def voices(
        provider: ProviderName,
        model: str,
        limit: int = Query(25, ge=1, le=100),
        cursor: str | None = None,
    ) -> VoicesResponse:
        if model not in VOICE_TTS_MODELS[provider]:
            raise HTTPException(422, "Choose a documented TTS model for this provider.")
        try:
            key = store.key(await store.read(), provider)
            if key is None:
                raise ValueError("Configure the selected TTS provider key first.")
            if provider == "sarvam":
                await catalogue(key, client)
            results, next_cursor = await list_voices(
                client, provider, model, key.get_secret_value(), limit, cursor
            )
        except (httpx.HTTPError, ValueError) as error:
            raise provider_error(error) from error
        return VoicesResponse(
            provider=provider, model=model, voices=results, next_cursor=next_cursor
        )

    @router.put("/tts/{provider}/credential")
    @router.put("/providers/{provider}/credential")
    async def update_provider_credential(
        provider: ProviderName,
        payload: CredentialRequest,
    ) -> dict[str, bool]:
        if provider == "sarvam":
            return await update_credential(payload)
        try:
            await discover_models(provider, payload.api_key, client)
            await store.save_key(payload.api_key, provider)
        except (httpx.HTTPError, ValueError) as error:
            raise provider_error(error) from error
        return {"configured": True}

    return router
