"""Local service settings loaded without exposing credential values."""

from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import phonenumbers
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVICE_ROOT = Path(__file__).resolve().parents[3]
STT_MODEL: Final = "saaras:v4"
RP_MODEL = "sarvam-105b-conversations"
TTS_MODEL: Final = "bulbul:v4-flash"
DEFAULT_TTS_PACE = 0.88
type ProviderName = Literal["sarvam", "openai", "cartesia"]
type ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]
GRADING_MODEL = "sarvam-105b"
SECONDS_PER_MINUTE = 60
MAX_CALL_SECONDS = 30 * SECONDS_PER_MINUTE
SCREENING_TIMEZONE = ZoneInfo("Asia/Kolkata")
OPENING_ALLOWANCE_SECONDS = 90
FINAL_ANSWER_GRACE_SECONDS = 8
FIXTURE_TENANT_SLUG = "standalone-voice-fixture"
INDIA_DIALING_PREFIX = "+91"
INDIA_NATIONAL_NUMBER_LENGTH = 10
# The initial call plus three retries spaced through the booked slot.
MAX_DIAL_ATTEMPTS = 4
# A booking allows the initial call plus four callbacks; reconnects use the whole budget.
BOOKING_ATTEMPT_LIMIT = 5
MAX_WORKERS = 50
MOBILE_TYPES = frozenset(
    {phonenumbers.PhoneNumberType.MOBILE, phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE}
)


def india_phone(value: str, *, live: bool) -> str:
    """Check the dialing format and, for live calls, validate the Indian number."""
    normalized = "".join(char for char in value if not char.isspace() and char not in "()-")
    digits = normalized.removeprefix(INDIA_DIALING_PREFIX)
    if (
        digits == normalized
        or len(digits) != INDIA_NATIONAL_NUMBER_LENGTH
        or not digits.isascii()
        or not digits.isdigit()
    ):
        raise ValueError("An Indian +91 number is required.")
    if live and not phonenumbers.is_valid_number(phonenumbers.parse(normalized, "IN")):
        raise ValueError("The live Indian number is invalid.")
    return normalized


def india_mobile(value: str) -> str:
    """Validate a destination the carrier will dial; landlines cannot take the screening."""
    normalized = india_phone(value, live=True)
    if phonenumbers.number_type(phonenumbers.parse(normalized, "IN")) not in MOBILE_TYPES:
        raise ValueError("A live call needs an Indian mobile number.")
    return normalized


class Settings(BaseSettings):
    """Configure the standalone service and its explicitly enabled live mode."""

    model_config = SettingsConfigDict(
        env_prefix="VOICE_AGENT_",
        env_file=SERVICE_ROOT / ".env",
        env_ignore_empty=True,
        extra="ignore",
    )
    environment: Literal["development", "test", "production"] = "development"
    mode: Literal["fake", "live"] = "fake"
    local_docker: bool = False
    redis_url: SecretStr | None = None
    ats_enabled: bool = False
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    langfuse_environment: str | None = None
    database_url: SecretStr | None = None
    migration_database_url: SecretStr | None = None
    plivo_auth_id: str = Field(default="", max_length=128)
    plivo_auth_token: SecretStr | None = None
    plivo_from_number: str = ""
    test_numbers: str = ""
    dial_policy: Literal["allowlist", "any"] = "allowlist"
    max_dial_attempts: int = Field(default=MAX_DIAL_ATTEMPTS, ge=1, le=BOOKING_ATTEMPT_LIMIT)
    # The Plivo account's channel limit; it caps live calls and concurrent dial jobs.
    max_concurrent_calls: int = Field(default=5, ge=1, le=MAX_WORKERS)
    grade_workers_min: int = Field(default=1, ge=0, le=MAX_WORKERS)
    grade_workers_max: int = Field(default=3, ge=1, le=MAX_WORKERS)
    worker_idle_seconds: float = Field(default=60, gt=0)
    internal_token: SecretStr | None = Field(default=None, min_length=32)
    credential_key: SecretStr | None = None
    public_origin: str = ""
    sarvam_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    cartesia_api_key: SecretStr | None = None
    sarvam_voice: str = Field(default="shubh_enhi_ads", min_length=1, max_length=40)
    # Providers a company may choose; add openai or cartesia after a real test call with each.
    voice_providers: str = "sarvam"
    acknowledgement_dir: Path = SERVICE_ROOT / "var" / "acknowledgements"

    @model_validator(mode="after")
    def validate_live(self) -> "Settings":
        """Require the carrier configuration before a live worker can start."""
        if self.environment == "production" and self.mode != "live":
            raise ValueError("Fake calls are forbidden in production.")
        if self.grade_workers_min > self.grade_workers_max:
            raise ValueError("VOICE_AGENT_GRADE_WORKERS_MIN exceeds its MAX.")
        if self.environment == "production" and "dial_policy" not in self.model_fields_set:
            raise ValueError("Set VOICE_AGENT_DIAL_POLICY explicitly in production.")
        if self.mode != "live":
            return self
        if not all(
            (
                self.plivo_auth_id,
                self.plivo_auth_token,
                self.plivo_from_number,
                self.public_origin,
            )
        ):
            raise ValueError("Live mode requires Plivo and a public origin.")
        india_phone(self.plivo_from_number, live=True)
        if self.dial_policy == "allowlist" and not self.allowed_destinations():
            raise ValueError("The allowlist dial policy needs at least one opted-in test number.")
        origin = urlsplit(self.public_origin)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username
            or origin.password
            or origin.path
            or origin.query
            or origin.fragment
        ):
            raise ValueError("Use a public HTTPS origin without a path or trailing slash.")
        return self

    def allowed_destinations(self) -> set[str]:
        """Read the explicitly opted-in test destinations."""
        return {
            india_phone(number, live=True)
            for number in self.test_numbers.split(",")
            if number.strip()
        }

    def offered_voice_providers(self) -> set[str]:
        """Read the speech providers companies can choose from."""
        return {name.strip() for name in self.voice_providers.split(",") if name.strip()}

    def secret_database_url(self, *, owner: bool = False) -> str:
        """Resolve a DSN and limit the standalone service to its local database."""
        secret = self.migration_database_url if owner else self.database_url
        if secret is None:
            raise ValueError("Set the voice database URL for the selected runtime.")
        value = secret.get_secret_value()
        parsed = urlsplit(value)
        databases = {"/frontdesk_voice_dev", "/frontdesk_voice_test"}
        if self.ats_enabled or self.local_docker:
            databases.update({"/frontdesk_phase2_ui", "/frontdesk_ats_local"})
        local_host = parsed.hostname in {"127.0.0.1", "localhost"} or (
            self.local_docker and parsed.hostname == "frontdesk-postgres"
        )
        if (
            parsed.scheme != "postgresql"
            or not local_host
            or parsed.path not in databases
            or not parsed.username
            or parsed.query
        ):
            raise ValueError("Use the dedicated local Frontdesk voice PostgreSQL database.")
        if not owner and parsed.username != "frontdesk_voice":
            raise ValueError("The voice runtime requires the restricted frontdesk_voice login.")
        return value
