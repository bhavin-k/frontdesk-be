"""Let the recruitment API manage each company's call voice and provider keys."""

from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Response
from pydantic import ValidationError

from voice_agent.adapters.company_voice import (
    CompanyVoice,
    TooManySamples,
    VoiceChoice,
    VoiceState,
    refused,
)
from voice_agent.adapters.voice_catalogue import CatalogueVoice
from voice_agent.api.auth import internal_router
from voice_agent.api.models import CredentialRequest
from voice_agent.core.config import ProviderName, Settings
from voice_agent.modules.screening.contracts import Language

FAILURES = (httpx.HTTPError, ValueError, TooManySamples)


def failure(error: Exception) -> HTTPException:
    """Explain a failure in words an admin can act on, without provider details."""
    if isinstance(error, TooManySamples):
        return HTTPException(429, "That is a lot of samples. Wait a minute and try again.")
    if isinstance(error, httpx.HTTPStatusError) and refused(error):
        return HTTPException(
            422, "The provider did not accept the key. Check the key and the credit on the account."
        )
    if isinstance(error, ValueError) and not isinstance(error, ValidationError):
        return HTTPException(422, str(error))
    return HTTPException(502, "The voice provider is not answering. Try again in a minute.")


def routes(settings: Settings, company: CompanyVoice) -> APIRouter:
    """Expose the settings, voices, samples and keys of one company at a time."""
    router = internal_router(settings)
    if router is None:
        return APIRouter()

    @router.get("/tenants/{tenant}/voice")
    async def read(tenant: UUID) -> VoiceState:
        return await company.state(tenant)

    @router.put("/tenants/{tenant}/voice")
    async def choose(tenant: UUID, payload: VoiceChoice) -> VoiceState:
        try:
            await company.save(tenant, payload)
        except FAILURES as error:
            raise failure(error) from error
        return await company.state(tenant)

    @router.get("/tenants/{tenant}/voice/{provider}/voices")
    async def voices(tenant: UUID, provider: ProviderName) -> list[CatalogueVoice]:
        try:
            return await company.voices(tenant, provider)
        except FAILURES as error:
            raise failure(error) from error

    @router.get("/tenants/{tenant}/voice/{provider}/sample")
    async def sample(
        tenant: UUID, provider: ProviderName, voice: str, language: Language
    ) -> Response:
        try:
            audio = await company.sample(tenant, provider, voice, language)
        except FAILURES as error:
            raise failure(error) from error
        return Response(audio, media_type="audio/wav")

    @router.put("/tenants/{tenant}/voice/{provider}/key")
    async def save_key(
        tenant: UUID, provider: ProviderName, payload: CredentialRequest
    ) -> VoiceState:
        try:
            await company.save_key(tenant, provider, payload.api_key)
        except FAILURES as error:
            raise failure(error) from error
        return await company.state(tenant)

    @router.delete("/tenants/{tenant}/voice/{provider}/key")
    async def delete_key(tenant: UUID, provider: ProviderName) -> VoiceState:
        await company.delete_key(tenant, provider)
        return await company.state(tenant)

    return router
