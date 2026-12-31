import os
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from starlette.requests import Request

from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.auth.routes.dependencies import client_address
from recruitment.modules.auth.services.platform_mail import PlatformMail

SECRET = "fictional-proxy-secret-0123456789abcdef"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    # The integration database environment must not leak into these settings.
    for key in list(os.environ):
        if key.startswith("RECRUITMENT_"):
            monkeypatch.delenv(key)


def settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        auth_database_url="postgresql+psycopg://fixture@127.0.0.1/frontdesk_auth_test",
        **overrides,
    )


def request(headers: dict[str, str]) -> Request:
    raw = [(key.encode(), value.encode()) for key, value in headers.items()]
    return Request({"type": "http", "headers": raw, "client": ("172.18.0.5", 50000)})


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (
            {"x-frontdesk-client-ip": "203.0.113.7", "x-frontdesk-proxy-secret": SECRET},
            "203.0.113.7",
        ),
        (
            {"x-frontdesk-client-ip": "203.0.113.7", "x-frontdesk-proxy-secret": "guess"},
            "172.18.0.5",
        ),
        ({"x-frontdesk-client-ip": "203.0.113.7"}, "172.18.0.5"),
        ({"x-frontdesk-client-ip": "not-an-ip", "x-frontdesk-proxy-secret": SECRET}, None),
    ],
)
def test_client_address_trusts_the_header_only_with_the_proxy_secret(headers, expected):
    services = SimpleNamespace(auth=SimpleNamespace(settings=settings(proxy_secret=SECRET)))
    assert client_address(request(headers), services) == expected


def test_platform_mail_fake_mode_captures_instead_of_sending():
    mail = PlatformMail(settings(composio_mode="fake"))
    mail.send("candidate@example.com", "Your code", "Your Frontdesk verification code is 123456.")
    assert list(mail.outbox) == [
        {
            "to": "candidate@example.com",
            "subject": "Your code",
            "body": "Your Frontdesk verification code is 123456.",
        }
    ]


def test_platform_mail_sends_from_the_verified_platform_mailbox():
    mail = PlatformMail(
        settings(
            composio_mode="live",
            composio_api_key=SecretStr("fictional"),
            platform_composio_account_id="ca_platform",
            platform_composio_user_id="frontdesk-platform",
        )
    )
    sent: list[tuple[dict[str, object], dict[str, object]]] = []
    lookups: list[str] = []

    class Adapter:
        fake = False

        def verified_address(self, account: str, user: str, provider: str) -> str:
            lookups.append(account)
            return "accounts@frontdesk.example"

        def send(self, mailbox, message, body):
            sent.append((mailbox, message))
            return {}

    mail.adapter = Adapter()
    mail.send("a@example.com", "Reset", "body")
    mail.send("b@example.com", "Reset", "body")
    assert lookups == ["ca_platform"]
    mailbox, message = sent[0]
    assert mailbox["mailbox_address"] == "accounts@frontdesk.example"
    assert mailbox["composio_connected_account_id"] == "ca_platform"
    assert str(message["provider_thread_id"]).startswith("pending:")
    assert str(message["internet_message_id"]).endswith("@frontdesk.example>")


def test_platform_mail_requires_the_platform_mailbox_in_live_mode():
    mail = PlatformMail(settings(composio_mode="live", composio_api_key=SecretStr("fictional")))
    with pytest.raises(AppError, match="temporarily unavailable"):
        mail.send("a@example.com", "Reset", "body")
