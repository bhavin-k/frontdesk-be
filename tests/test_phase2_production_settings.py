import os

import pytest
from pydantic import ValidationError

from recruitment.core.config import Settings

PRODUCTION = {
    "environment": "production",
    "auth_database_url": "postgresql+psycopg://fixture@127.0.0.1/frontdesk_voice_test",
    "provider_mode": "real",
    "composio_mode": "live",
    "composio_api_key": "fictional-composio-key",
    "composio_webhook_secret": "fictional-webhook-secret",
    "public_app_url": "https://frontdesk.example.com",
    "platform_composio_account_id": "ca_fictional",
    "platform_composio_user_id": "frontdesk-platform",
    "proxy_secret": "fictional-proxy-secret-0123456789abcdef",
}


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    # The integration database environment must not leak into these settings.
    for key in list(os.environ):
        if key.startswith("RECRUITMENT_"):
            monkeypatch.delenv(key)


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **{**PRODUCTION, **overrides})


def test_production_accepts_live_configured_providers():
    assert settings().environment == "production"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"composio_mode": "fake"}, "Fake providers"),
        ({"provider_mode": "fake"}, "Fake providers"),
        ({"composio_api_key": None}, "Composio API key"),
        ({"composio_api_key": ""}, "Composio API key"),
        ({"composio_webhook_secret": None}, "webhook secret"),
        ({"public_app_url": "http://frontdesk.example.com"}, "requires HTTPS"),
        ({"public_app_url": "http://localhost:3100"}, "requires HTTPS"),
        ({"platform_composio_account_id": ""}, "platform Composio mailbox"),
        ({"platform_composio_user_id": ""}, "platform Composio mailbox"),
        ({"proxy_secret": None}, "proxy secret"),
        ({"proxy_secret": "short"}, "proxy secret"),
    ],
)
def test_production_refuses_fake_or_unconfigured_providers(overrides, message):
    with pytest.raises(ValidationError, match=message):
        settings(**overrides)


def test_development_still_allows_fake_composio_over_loopback_http():
    development = settings(
        environment="development",
        composio_mode="fake",
        composio_api_key=None,
        composio_webhook_secret=None,
        public_app_url="http://localhost:3100",
    )
    assert development.composio_mode == "fake"
