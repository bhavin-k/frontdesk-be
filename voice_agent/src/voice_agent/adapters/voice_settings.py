"""Persist the standalone tenant's Sarvam selections and encrypted credential."""

from hashlib import sha256

from cryptography.fernet import Fernet, InvalidToken
from psycopg.types.json import Jsonb
from pydantic import Field, SecretStr, model_validator

from voice_agent.adapters.database import Database
from voice_agent.adapters.provider_models import REASONING_OPTIONS, STAGE_MODELS, STAGES, Stage
from voice_agent.adapters.voices import built_in_voices
from voice_agent.core.config import (
    DEFAULT_TTS_PACE,
    FIXTURE_TENANT_SLUG,
    GRADING_MODEL,
    RP_MODEL,
    STT_MODEL,
    TTS_MODEL,
    ProviderName,
    ReasoningEffort,
    Settings,
)
from voice_agent.modules.screening.contracts import Contract


class VoiceModels(Contract):
    """Stage selections compatible with the pinned provider adapters."""

    frp: str = GRADING_MODEL
    frp_provider: ProviderName = "sarvam"
    frp_reasoning: ReasoningEffort | None = None
    rp: str = RP_MODEL
    rp_provider: ProviderName = "sarvam"
    rp_reasoning: ReasoningEffort | None = None
    stt: str = STT_MODEL
    stt_provider: ProviderName = "sarvam"
    grader: str = GRADING_MODEL
    grader_provider: ProviderName = "sarvam"
    grader_reasoning: ReasoningEffort | None = None
    tts_provider: ProviderName = "sarvam"
    tts: str = TTS_MODEL
    voice: str = Field(
        default="shubh_enhi_ads", min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$"
    )
    pace: float = Field(default=DEFAULT_TTS_PACE, ge=0.6, le=1.5)

    @model_validator(mode="after")
    def validate_roles(self) -> "VoiceModels":
        """Keep incompatible stage choices and voice IDs out of new screenings."""
        choices = self.stage_providers()
        for stage in STAGES:
            if getattr(self, stage) not in STAGE_MODELS[choices[stage]].get(stage, ()):
                raise ValueError(f"The selected {stage} model is unavailable for its provider.")
        for stage in ("rp", "frp", "grader"):
            effort = getattr(self, f"{stage}_reasoning")
            if effort is not None and effort not in REASONING_OPTIONS.get(getattr(self, stage), ()):
                raise ValueError(
                    f"The selected {stage} model does not support that reasoning effort."
                )
        if self.tts_provider != "cartesia" and self.voice not in built_in_voices(
            self.tts_provider, self.tts
        ):
            raise ValueError("Choose a speaker from the selected TTS model.")
        return self

    def stage_providers(self) -> dict[Stage, ProviderName]:
        """Return the independent provider binding for every stage."""
        return {
            "stt": self.stt_provider,
            "rp": self.rp_provider,
            "tts": self.tts_provider,
            "frp": self.frp_provider,
            "grader": self.grader_provider,
        }


class StoredVoiceSettings(Contract):
    """The private settings document stored under the fixture tenant."""

    models: VoiceModels | None = None
    credential: str | None = None
    credential_sha256: str | None = None
    openai_credential: str | None = None
    openai_credential_sha256: str | None = None
    cartesia_credential: str | None = None
    cartesia_credential_sha256: str | None = None


class VoiceSettings:
    """Read configuration on demand so model and key changes need no restart."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings

    async def read(self) -> StoredVoiceSettings:
        """Read just the voice agent namespace in the tenant settings."""
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    "SELECT settings -> 'voice_agent' AS voice FROM tenants WHERE slug = %s",
                    (FIXTURE_TENANT_SLUG,),
                )
            ).fetchone()
        return StoredVoiceSettings.model_validate(row["voice"] if row and row["voice"] else {})

    def models(self, saved: StoredVoiceSettings) -> VoiceModels:
        """Apply the original environment voice as a fallback for older setups."""
        return saved.models or VoiceModels(voice=self.settings.sarvam_voice)

    def key(
        self, saved: StoredVoiceSettings, provider: ProviderName = "sarvam"
    ) -> SecretStr | None:
        """Decrypt only at the provider boundary, with the existing .env fallback."""
        encrypted, fallback = {
            "sarvam": (saved.credential, self.settings.sarvam_api_key),
            "openai": (saved.openai_credential, self.settings.openai_api_key),
            "cartesia": (saved.cartesia_credential, self.settings.cartesia_api_key),
        }[provider]
        if encrypted is None:
            return fallback
        try:
            return SecretStr(self.cipher().decrypt(encrypted.encode()).decode())
        except InvalidToken as error:
            raise ValueError("The stored provider key could not be decrypted.") from error

    async def save_models(self, models: VoiceModels) -> None:
        """Replace only the selected models, preserving concurrent key changes."""
        await self._merge({"models": models.model_dump(mode="json")})

    async def save_key(self, key: SecretStr, provider: ProviderName = "sarvam") -> None:
        """Save a fingerprint and authenticated ciphertext in the same transaction."""
        raw = key.get_secret_value().encode()
        field = "credential" if provider == "sarvam" else f"{provider}_credential"
        await self._merge(
            {
                field: self.cipher().encrypt(raw).decode(),
                f"{field}_sha256": sha256(raw).hexdigest(),
            }
        )

    def cipher(self) -> Fernet:
        """Encrypt stored provider keys with the deployment's key."""
        key = self.settings.credential_key
        if key is None:
            raise ValueError("Set VOICE_AGENT_CREDENTIAL_KEY before storing a provider key.")
        try:
            return Fernet(key.get_secret_value())
        except ValueError as error:
            raise ValueError("VOICE_AGENT_CREDENTIAL_KEY must be a valid Fernet key.") from error

    async def _merge(self, patch: dict[str, object]) -> None:
        async with self.db.transaction() as conn:
            result = await conn.execute(
                """
                UPDATE tenants SET settings = jsonb_set(
                    settings, '{voice_agent}',
                    COALESCE(settings -> 'voice_agent', '{}'::jsonb) || %s
                ) WHERE slug = %s
                """,
                (Jsonb(patch), FIXTURE_TENANT_SLUG),
            )
            if result.rowcount != 1:
                raise ValueError("Run the voice database bootstrap before saving settings.")
