"""Keep each company's call voice and provider keys, and play samples of the voices."""

import asyncio
import logging
from collections import OrderedDict, deque
from io import BytesIO
from time import monotonic
from typing import Any, Literal
from uuid import UUID
from wave import open as open_wave

import httpx
from cryptography.fernet import InvalidToken
from pydantic import SecretStr

from voice_agent.adapters.database import Database
from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.adapters.sarvam import Sarvam
from voice_agent.adapters.voice_catalogue import (
    DEFAULT_VOICE,
    DEFAULT_VOICE_NAME,
    ENGLISH,
    CatalogueVoice,
    cartesia_voice,
    openai_voices,
    sarvam_voices,
    voice_model,
)
from voice_agent.adapters.voice_settings import VoiceSettings
from voice_agent.adapters.voices import OPENAI_VOICES, TTS_MODELS, ExternalSpeech, list_voices
from voice_agent.core.config import (
    DEFAULT_TTS_PACE,
    RP_MODEL,
    STT_MODEL,
    TTS_MODEL,
    ProviderName,
    Settings,
)
from voice_agent.modules.screening.contracts import (
    AllowedLanguages,
    Contract,
    FrozenConfig,
    Language,
)

logger = logging.getLogger(__name__)
PROVIDER_NAMES: dict[ProviderName, str] = {
    "sarvam": "Sarvam",
    "openai": "OpenAI",
    "cartesia": "Cartesia",
}
SAMPLE_TEXT: dict[Language, str] = {
    "en-IN": "Hello, I'm Frontdesk's AI screening assistant. "
    "Is now a good time to talk about your application?",
    "hi-IN": "नमस्ते, मैं फ़्रंटडेस्क की एआई सहायक हूँ। क्या हम अभी आपके आवेदन के बारे में बात कर सकते हैं?",
}
KEY_CHECK_TEXT = "Hello."
KEY_CHECK_TIMEOUT_SECONDS = 5
SAMPLE_CACHE_SIZE = 200
SAMPLES_PER_MINUTE = 30
SAMPLE_WINDOW_SECONDS = 60
CARTESIA_PAGE_SIZE = 100
# The recommended model first. Each one passed test calls or transcriptions;
# sarvam-105b and glm5.3 did not handle a candidate who could not talk, so they are left out.
LISTENING_MODELS = [STT_MODEL, "saaras:v3-realtime"]
THINKING_MODELS = [RP_MODEL, "gemma4"]

type ProviderStatus = Literal["included", "connected", "rejected", "needs_key", "coming_soon"]


class ProviderState(Contract):
    """A provider as shown to an admin; the key itself is never returned."""

    provider: ProviderName
    status: ProviderStatus
    last_four: str | None = None


class VoiceState(Contract):
    """The voice new bookings get, and the providers a company can choose from."""

    provider: ProviderName = "sarvam"
    voice: str = DEFAULT_VOICE
    voice_name: str = DEFAULT_VOICE_NAME
    languages: list[Language] = ENGLISH
    listening_model: str = STT_MODEL
    thinking_model: str = RP_MODEL
    listening_models: list[str] = LISTENING_MODELS
    thinking_models: list[str] = THINKING_MODELS
    providers: list[ProviderState]
    can_store_keys: bool


class VoiceChoice(Contract):
    provider: ProviderName
    voice: str
    languages: AllowedLanguages
    listening_model: str = STT_MODEL
    thinking_model: str = RP_MODEL


class TooManySamples(Exception):
    """The company asked for too many new samples within a minute."""


def refused(error: httpx.HTTPStatusError) -> bool:
    """Tell a key, credit or voice the provider refuses from a temporary failure."""
    status = error.response.status_code
    if status == httpx.codes.TOO_MANY_REQUESTS:
        # Sarvam and OpenAI report used-up credit with the same status as a busy moment.
        return "insufficient_quota" in error.response.text
    return error.response.is_client_error and status != httpx.codes.REQUEST_TIMEOUT


def wav(pcm: bytes) -> bytes:
    output = BytesIO()
    with open_wave(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(MEDIA_SAMPLE_RATE)
        audio.writeframes(pcm)
    return output.getvalue()


class CompanyVoice:
    """Store a company's choices and resolve the voice and key of each of its calls."""

    def __init__(
        self, db: Database, settings: Settings, client: httpx.AsyncClient, platform: VoiceSettings
    ) -> None:
        self.db, self.settings, self.client, self.platform = db, settings, client, platform
        # shortcut: samples live in this process, move them to Redis if the agent gets replicas.
        self.samples: OrderedDict[tuple[object, ...], bytes] = OrderedDict()
        self.generated: dict[UUID, deque[float]] = {}

    async def state(self, tenant: UUID) -> VoiceState:
        async with self.db.transaction() as conn:
            choice = await (
                await conn.execute(
                    """SELECT provider, voice, voice_name, languages,
                              listening_model, thinking_model
                       FROM voice_preferences WHERE tenant_id = %s""",
                    (tenant,),
                )
            ).fetchone()
            keys = {
                row["provider"]: row
                for row in await (
                    await conn.execute(
                        """SELECT provider, status, last_four
                           FROM voice_credentials WHERE tenant_id = %s""",
                        (tenant,),
                    )
                ).fetchall()
            }
        return VoiceState(
            **(choice or {}),
            providers=[self.provider_state(name, keys.get(name)) for name in TTS_MODELS],
            can_store_keys=self.settings.credential_key is not None,
        )

    def provider_state(self, provider: ProviderName, key: dict[str, Any] | None) -> ProviderState:
        if provider not in self.settings.offered_voice_providers():
            return ProviderState(provider=provider, status="coming_soon")
        if key:
            return ProviderState(
                provider=provider,
                status="connected" if key["status"] == "active" else "rejected",
                last_four=key["last_four"],
            )
        return ProviderState(
            provider=provider, status="included" if provider == "sarvam" else "needs_key"
        )

    async def voices(self, tenant: UUID, provider: ProviderName) -> list[CatalogueVoice]:
        """List the voices a company can pick from a provider."""
        if provider == "sarvam":
            return sarvam_voices()
        key = await self.chosen_key(tenant, provider)
        if provider == "openai":
            return openai_voices()
        # shortcut: the first 100 voices per language, add paging when a company needs more.
        return [
            cartesia_voice(option)
            for language in ("en", "hi")
            for option in (
                await list_voices(
                    self.client,
                    provider,
                    TTS_MODELS[provider][0],
                    key.get_secret_value(),
                    CARTESIA_PAGE_SIZE,
                    None,
                    language=language,
                )
            )[0]
        ]

    async def save(self, tenant: UUID, choice: VoiceChoice) -> None:
        """Store a voice that speaks every chosen language."""
        offered = {voice.id: voice for voice in await self.voices(tenant, choice.provider)}
        voice = offered.get(choice.voice)
        if voice is None:
            raise ValueError("Choose a voice from the list.")
        languages = sorted(choice.languages)
        if "en-IN" not in languages:
            raise ValueError("Calls start in English, so English must stay on.")
        if not set(languages) <= set(voice.languages):
            raise ValueError("This voice speaks English only. Choose a voice that speaks both.")
        if (
            choice.listening_model not in LISTENING_MODELS
            or choice.thinking_model not in THINKING_MODELS
        ):
            raise ValueError("Choose a model from the list.")
        async with self.db.transaction() as conn:
            await conn.execute(
                """INSERT INTO voice_preferences
                       (tenant_id, provider, model, voice, voice_name, languages,
                        listening_model, thinking_model)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id) DO UPDATE SET
                       provider = EXCLUDED.provider, model = EXCLUDED.model,
                       voice = EXCLUDED.voice, voice_name = EXCLUDED.voice_name,
                       languages = EXCLUDED.languages,
                       listening_model = EXCLUDED.listening_model,
                       thinking_model = EXCLUDED.thinking_model, updated_at = now()""",
                (
                    tenant,
                    choice.provider,
                    voice.model,
                    voice.id,
                    voice.name,
                    languages,
                    choice.listening_model,
                    choice.thinking_model,
                ),
            )

    async def save_key(self, tenant: UUID, provider: ProviderName, key: SecretStr) -> None:
        """Store an encrypted key once the provider has spoken a word with it."""
        self.require_offered(provider)
        cipher = self.platform.cipher()
        await self.speak_once(provider, key)
        raw = key.get_secret_value()
        async with self.db.transaction() as conn:
            await conn.execute(
                """INSERT INTO voice_credentials (tenant_id, provider, ciphertext, last_four)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (tenant_id, provider) DO UPDATE SET
                       ciphertext = EXCLUDED.ciphertext, last_four = EXCLUDED.last_four,
                       status = 'active', updated_at = now()""",
                (tenant, provider, cipher.encrypt(raw.encode()).decode(), raw[-4:]),
            )

    async def delete_key(self, tenant: UUID, provider: ProviderName) -> None:
        """Forget a key; a voice that needed it goes back to the default."""
        async with self.db.transaction() as conn:
            await conn.execute(
                "DELETE FROM voice_credentials WHERE (tenant_id, provider) = (%s, %s)",
                (tenant, provider),
            )
            if provider != "sarvam":
                await conn.execute(
                    """UPDATE voice_preferences SET provider = 'sarvam', model = %s,
                           voice = %s, voice_name = %s, updated_at = now()
                       WHERE (tenant_id, provider) = (%s, %s)""",
                    (TTS_MODEL, DEFAULT_VOICE, DEFAULT_VOICE_NAME, tenant, provider),
                )

    async def sample(
        self, tenant: UUID, provider: ProviderName, voice: str, language: Language
    ) -> bytes:
        """Speak the opening of a call at phone quality, once per voice and language."""
        owner = None if provider == "sarvam" else tenant
        cached = (owner, provider, voice, language)
        if cached in self.samples:
            self.samples.move_to_end(cached)
            return self.samples[cached]
        offered = {item.id: item for item in await self.voices(tenant, provider)}
        if voice not in offered or language not in offered[voice].languages:
            raise ValueError("Choose a voice from the list.")
        self.count_sample(tenant)
        key = await self.chosen_key(tenant, provider)
        speech = self.speech(provider, key, voice)
        audio = wav(await speech.synthesize(SAMPLE_TEXT[language], language, voice))
        self.samples[cached] = audio
        if len(self.samples) > SAMPLE_CACHE_SIZE:
            self.samples.popitem(last=False)
        return audio

    def count_sample(self, tenant: UUID) -> None:
        recent, now = self.generated.setdefault(tenant, deque()), monotonic()
        while recent and now - recent[0] > SAMPLE_WINDOW_SECONDS:
            recent.popleft()
        if len(recent) >= SAMPLES_PER_MINUTE:
            raise TooManySamples()
        recent.append(now)

    async def check_before_call(self, tenant: UUID, config: FrozenConfig) -> None:
        """Retire a key the provider refuses, so the call uses the platform voice instead."""
        credential = await self.credential(tenant, config.tts_provider)
        if credential is None or credential["status"] != "active":
            return
        key = self.decrypt(credential)
        try:
            if key is not None:
                async with asyncio.timeout(KEY_CHECK_TIMEOUT_SECONDS):
                    await self.speak_once(config.tts_provider, key, config.voice)
                return
        except httpx.HTTPStatusError as error:
            if not refused(error):
                logger.warning("voice_key_check_unavailable", extra={"tenant_id": str(tenant)})
                return
        except (httpx.HTTPError, TimeoutError, ValueError):
            logger.warning("voice_key_check_unavailable", extra={"tenant_id": str(tenant)})
            return
        await self.reject(tenant, config.tts_provider)

    async def for_call(
        self, tenant: UUID, config: FrozenConfig
    ) -> tuple[FrozenConfig, SecretStr | None]:
        """Return the voice and key to speak with, or the platform default when a key is gone."""
        provider = config.tts_provider
        if key := await self.own_key(tenant, provider):
            return config, key
        platform = await self.platform.read()
        if provider == "sarvam":
            return config, self.platform.key(platform)
        fallback = config.model_copy(
            update={
                "tts_provider": "sarvam",
                "voice": DEFAULT_VOICE,
                "models": {**config.models, "tts": TTS_MODEL},
            }
        )
        return fallback, self.platform.key(platform)

    async def reject(self, tenant: UUID, provider: ProviderName) -> None:
        """Mark the key once and tell HR once."""
        async with self.db.transaction() as conn:
            changed = await conn.execute(
                """UPDATE voice_credentials SET status = 'rejected', updated_at = now()
                   WHERE (tenant_id, provider) = (%s, %s) AND status = 'active'""",
                (tenant, provider),
            )
            if changed.rowcount:
                await conn.execute(
                    "INSERT INTO hr_alerts (tenant_id, label, voice_provider) VALUES (%s, %s, %s)",
                    (
                        tenant,
                        f"Your {PROVIDER_NAMES[provider]} key stopped working — "
                        "calls use the Frontdesk account until you replace it",
                        provider,
                    ),
                )
        logger.warning("voice_key_rejected", extra={"tenant_id": str(tenant), "provider": provider})

    async def credential(self, tenant: UUID, provider: ProviderName) -> dict[str, Any] | None:
        async with self.db.transaction() as conn:
            return await (
                await conn.execute(
                    """SELECT ciphertext, status FROM voice_credentials
                       WHERE (tenant_id, provider) = (%s, %s)""",
                    (tenant, provider),
                )
            ).fetchone()

    def decrypt(self, credential: dict[str, Any]) -> SecretStr | None:
        """None means the key was stored under an encryption key this server no longer has."""
        try:
            raw = self.platform.cipher().decrypt(credential["ciphertext"].encode())
        except (InvalidToken, ValueError):
            return None
        return SecretStr(raw.decode())

    async def own_key(self, tenant: UUID, provider: ProviderName) -> SecretStr | None:
        """The company's own key while the provider still accepts it."""
        credential = await self.credential(tenant, provider)
        if credential is None or credential["status"] != "active":
            return None
        return self.decrypt(credential)

    async def chosen_key(self, tenant: UUID, provider: ProviderName) -> SecretStr:
        """The company's own key, or the platform key for the included provider."""
        self.require_offered(provider)
        key = await self.own_key(tenant, provider)
        if key is None and provider == "sarvam":
            key = self.platform.key(await self.platform.read())
        if key is None:
            raise ValueError(f"Add a working {PROVIDER_NAMES[provider]} key first.")
        return key

    def require_offered(self, provider: ProviderName) -> None:
        if provider not in self.settings.offered_voice_providers():
            raise ValueError(f"{PROVIDER_NAMES[provider]} voices are not available yet.")

    def speech(self, provider: ProviderName, key: SecretStr, voice: str) -> Sarvam | ExternalSpeech:
        raw, model = key.get_secret_value(), voice_model(provider, voice)
        if provider == "sarvam":
            return Sarvam(raw, self.client, model, DEFAULT_TTS_PACE)
        return ExternalSpeech(self.client, provider, raw, model, DEFAULT_TTS_PACE)

    async def speak_once(
        self, provider: ProviderName, key: SecretStr, voice: str | None = None
    ) -> None:
        """Prove that the key can speak; only real speech also shows that credit is left."""
        if voice is None and provider == "cartesia":
            options, _ = await list_voices(
                self.client, provider, TTS_MODELS[provider][0], key.get_secret_value(), 1, None
            )
            if not options:
                raise ValueError("This Cartesia account has no voices.")
            voice = options[0].id
        elif voice is None:
            voice = DEFAULT_VOICE if provider == "sarvam" else OPENAI_VOICES[0]
        await self.speech(provider, key, voice).synthesize(KEY_CHECK_TEXT, "en-IN", voice)
