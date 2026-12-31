from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from recruitment.common.models.usage import ModelRate

OPENAI_BASE_URL = "https://api.openai.com/v1"
SARVAM_CHAT_BASE_URL = "https://api.sarvam.ai/v2"
LLMAPIFormat = Literal["responses", "chat_completions"]
LLMOutputMode = Literal["json_schema", "json_object", "text"]
MAX_QUEUE_WORKERS = 16
# Queues the Phase 2 worker consumes; the voice agent consumes dial and grade.
PHASE2_QUEUES = ("intake", "transcript", "email_in", "email_out")


def is_local_postgres_host(hostname: str | None, *, local_docker: bool = False) -> bool:
    return hostname in {"localhost", "127.0.0.1", "::1"} or (
        local_docker and hostname == "frontdesk-postgres"
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RECRUITMENT_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        mode = init_settings().get("environment") or env_settings().get("environment")
        if mode == "test":
            return init_settings, env_settings, file_secret_settings
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    environment: Literal["development", "test", "production"] = "development"
    local_docker: bool = False
    auth_database_url: SecretStr
    auth_signing_key: SecretStr | None = None
    provider_mode: Literal["real", "fake"] = "real"
    usage_rates_inr: dict[str, ModelRate] = Field(default_factory=dict, max_length=100)
    usage_monthly_budget_inr: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    cv_token_ceiling: int = Field(default=20_000, ge=1, le=200_000)
    llm_request_tokens: int = Field(default=32_768, ge=1024, le=1_000_000)
    llm_output_tokens: int = Field(default=3072, ge=128, le=65_536)
    sarvam_api_key: SecretStr | None = None
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    langfuse_environment: str | None = None
    phase2_database_url: SecretStr | None = None
    phase2_asset_dir: Path = Path(".local/phase2-documents")
    recordings_dir: Path = Path("voice_agent/var/recordings")
    redis_url: SecretStr | None = None
    composio_api_key: SecretStr | None = None
    composio_mode: Literal["live", "fake"] = "fake"
    composio_test_sender: str = "biton.tree.hr@gmail.com"
    composio_webhook_secret: SecretStr | None = None
    composio_outlook_auth_config_id: str = ""
    composio_outlook_shared_auth_config_id: str = ""
    # The one platform-owned mailbox that sends account email (verification, password reset).
    platform_composio_account_id: str = ""
    platform_composio_user_id: str = ""
    platform_composio_provider: Literal["gmail", "outlook"] = "gmail"
    # Shared with the web app; only requests carrying it may state the browser's address.
    proxy_secret: SecretStr | None = None
    screening_link_secret: SecretStr | None = None
    ats_dial_enabled: bool = False
    screening_test_application_id: str = ""
    screening_test_slot: AwareDatetime | None = None
    screening_test_numbers: str = ""
    llm_provider: str = Field(default="openai", min_length=1, max_length=200, pattern=r"\S")
    llm_base_url: str = OPENAI_BASE_URL
    llm_api_key: SecretStr | None = None
    llm_api_format: Literal["auto", "responses", "chat_completions"] = "auto"
    llm_output_mode: LLMOutputMode = "json_schema"
    llm_timeout_seconds: float = Field(default=45, gt=0, le=120)
    # Compatibility with existing installations; never use this at a custom endpoint.
    openai_api_key: SecretStr | None = None
    profile_model: str = Field(default="gpt-6-luna", min_length=1, max_length=200, pattern=r"\S")
    profile_chat_disable_thinking: bool = False
    grader_model: str = Field(default="gpt-6.1-terra", min_length=1, max_length=200, pattern=r"\S")
    grader_chat_disable_thinking: bool = False
    public_app_url: str = "http://localhost:3100"
    document_converter_url: str = "http://127.0.0.1:8300"
    document_conversion_timeout_seconds: int = Field(default=60, ge=1, le=120)
    clamav_host: str = "127.0.0.1"
    clamav_port: int = 3310
    session_seconds: int = 3600
    auto_delete_enabled: bool = False
    session_limit: int = 10
    login_attempt_limit: int = 10
    lease_seconds: int = 300
    max_job_attempts: int = 3
    worker_poll_seconds: float = 1.0
    # Consumer threads per queue; each pool grows with its backlog and shrinks when idle.
    workers_intake_min: int = Field(default=1, ge=0, le=MAX_QUEUE_WORKERS)
    workers_intake_max: int = Field(default=4, ge=1, le=MAX_QUEUE_WORKERS)
    workers_transcript_min: int = Field(default=1, ge=0, le=MAX_QUEUE_WORKERS)
    workers_transcript_max: int = Field(default=2, ge=1, le=MAX_QUEUE_WORKERS)
    workers_email_in_min: int = Field(default=1, ge=0, le=MAX_QUEUE_WORKERS)
    workers_email_in_max: int = Field(default=3, ge=1, le=MAX_QUEUE_WORKERS)
    workers_email_out_min: int = Field(default=1, ge=0, le=MAX_QUEUE_WORKERS)
    workers_email_out_max: int = Field(default=3, ge=1, le=MAX_QUEUE_WORKERS)
    worker_idle_seconds: float = Field(default=60, gt=0)

    @field_validator("screening_test_slot", mode="before")
    @classmethod
    def empty_test_slot_is_unset(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("llm_provider")
    @classmethod
    def validate_ai_provider(cls, value: str) -> str:
        value = value.strip()
        if not value or value.casefold() == "fake":
            raise ValueError("Use a provider name; select local fakes with provider_mode instead.")
        return value

    @field_validator(
        "llm_api_key", "openai_api_key", "sarvam_api_key", "phase2_database_url", mode="before"
    )
    @classmethod
    def empty_ai_key_is_unset(cls, value: object) -> object:
        raw = value.get_secret_value() if isinstance(value, SecretStr) else value
        if isinstance(raw, str):
            return raw.strip() or None
        return value

    @field_validator("llm_base_url")
    @classmethod
    def validate_ai_endpoint(cls, value: str) -> str:
        endpoint = urlsplit(value)
        if (
            endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("AI endpoints require an HTTPS URL without credentials or query data.")
        return value.rstrip("/")

    @model_validator(mode="after")
    def production_guards(self) -> "Settings":
        if self.llm_output_tokens >= self.llm_request_tokens:
            raise ValueError("LLM output tokens must be less than the total request budget.")
        if self.environment == "production" and (
            self.provider_mode == "fake" or self.composio_mode == "fake"
        ):
            raise ValueError("Fake providers are forbidden in production.")
        if self.environment == "production" and not (
            self.composio_api_key and self.composio_webhook_secret
        ):
            raise ValueError("Production requires the Composio API key and webhook secret.")
        if self.environment == "production" and not (
            self.platform_composio_account_id and self.platform_composio_user_id
        ):
            raise ValueError("Production requires the platform Composio mailbox for account email.")
        if self.environment == "production" and not (
            self.proxy_secret and len(self.proxy_secret.get_secret_value()) >= 32
        ):
            raise ValueError("Production requires a proxy secret of at least 32 characters.")
        if self.llm_api() == "responses" and self.llm_output_mode != "json_schema":
            raise ValueError(
                "Responses requires json_schema output; use chat_completions otherwise"
            )
        parsed = urlsplit(self.public_app_url)
        local = parsed.hostname in {"localhost", "127.0.0.1"}
        if (
            not parsed.hostname
            or parsed.username
            or parsed.query
            or parsed.fragment
            or (
                parsed.scheme != "https"
                and not (parsed.scheme == "http" and local and self.environment != "production")
            )
        ):
            raise ValueError("The public app URL requires HTTPS (HTTP loopback in development).")
        converter = urlsplit(self.document_converter_url)
        if (
            converter.scheme not in {"http", "https"}
            or not converter.hostname
            or (converter.username or converter.query or converter.fragment)
        ):
            raise ValueError("Document converter requires a private HTTP(S) endpoint.")
        return self

    @model_validator(mode="after")
    def worker_bounds_are_ordered(self) -> "Settings":
        for queue in PHASE2_QUEUES:
            minimum, maximum = self.worker_bounds(queue)
            if minimum > maximum:
                raise ValueError(f"RECRUITMENT_WORKERS_{queue.upper()}_MIN exceeds its MAX.")
        return self

    def worker_bounds(self, queue: str) -> tuple[int, int]:
        """Read RECRUITMENT_WORKERS_<QUEUE>_MIN and _MAX for a Phase 2 queue."""
        return int(getattr(self, f"workers_{queue}_min")), int(
            getattr(self, f"workers_{queue}_max")
        )

    def llm_api(self) -> LLMAPIFormat:
        if self.llm_api_format != "auto":
            return self.llm_api_format
        return "responses" if self.llm_base_url == OPENAI_BASE_URL else "chat_completions"

    @model_validator(mode="after")
    def phase2_uses_local_postgres(self) -> "Settings":
        if self.phase2_database_url:
            urls = tuple(
                urlsplit(url.get_secret_value())
                for url in (
                    self.phase2_database_url,
                    self.auth_database_url,
                )
            )
            if any(
                not is_local_postgres_host(url.hostname, local_docker=self.local_docker)
                for url in urls
            ):
                raise ValueError(
                    "Frontdesk requires local PostgreSQL for intake and authentication."
                )
            if len({(url.port or 5432, url.path) for url in urls}) != 1:
                raise ValueError("Authentication and intake must use the same Frontdesk database.")
        return self

    def llm_key(self) -> SecretStr | None:
        if self.llm_api_key and self.llm_api_key.get_secret_value():
            return self.llm_api_key
        if self.llm_base_url.rstrip("/") == SARVAM_CHAT_BASE_URL:
            return self.sarvam_api_key
        if self.llm_base_url.rstrip("/") == OPENAI_BASE_URL:
            return self.openai_api_key
        return None
