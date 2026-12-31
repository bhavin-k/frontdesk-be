import json
import os
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from starlette.requests import Request

from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.auth.routes.dependencies import client_address
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.auth.services.platform_mail import PlatformMail
from recruitment.modules.bulk_intake.services.identity import recruiter_identity
from recruitment.modules.email.adapters import composio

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


MAIN_EMAIL = "accounts@company.example"


class FakeComposio:
    """Serves the Composio connected-account list, account lookups and the mail proxy."""

    def __init__(self, accounts: dict[str, tuple[str, str, str]]) -> None:
        # account id -> (user id, toolkit, mailbox address)
        self.accounts = accounts
        self.revoked: set[str] = set()
        self.lists = 0
        self.sent: list[str] = []

    def install(self, monkeypatch) -> None:
        real, transport = httpx.Client, httpx.MockTransport(self.handle)
        monkeypatch.setattr(
            composio,
            "httpx",
            SimpleNamespace(
                Client=lambda **options: real(transport=transport, **options),
                HTTPError=httpx.HTTPError,
            ),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3.1")
        if path == "/connected_accounts":
            self.lists += 1
            assert request.url.params["statuses"] == "ACTIVE"
            toolkit = request.url.params["toolkit_slugs"]
            items = [
                {"id": key, "user_id": user, "status": "ACTIVE", "toolkit": {"slug": kit}}
                for key, (user, kit, _) in self.accounts.items()
                if kit == toolkit
            ]
            return httpx.Response(200, json={"items": items, "next_cursor": None})
        if path.startswith("/connected_accounts/"):
            key = path.rpartition("/")[2]
            user, kit, _ = self.accounts[key]
            status = "EXPIRED" if key in self.revoked else "ACTIVE"
            return httpx.Response(
                200, json={"id": key, "user_id": user, "status": status, "toolkit": {"slug": kit}}
            )
        call = json.loads(request.content)
        key = call["connected_account_id"]
        if key in self.revoked:
            return httpx.Response(200, json={"status": 401, "data": {}})
        endpoint, address = call["endpoint"], self.accounts[key][2]
        if endpoint.endswith("/messages/send"):
            self.sent.append(key)
            return httpx.Response(200, json={"status": 200, "data": {"id": "sent"}})
        profile = (
            {"mail": address} if "graph.microsoft.com" in endpoint else {"emailAddress": address}
        )
        return httpx.Response(200, json={"status": 200, "data": profile})


def live_mail(
    monkeypatch, accounts, tenant_accounts=frozenset()
) -> tuple[PlatformMail, FakeComposio]:
    fake = FakeComposio(accounts)
    fake.install(monkeypatch)
    mail = PlatformMail(
        settings(
            composio_mode="live", composio_api_key=SecretStr("fictional"), main_email=MAIN_EMAIL
        ),
        lambda: set(tenant_accounts),
    )
    return mail, fake


def test_platform_mail_fake_mode_captures_instead_of_sending():
    mail = PlatformMail(settings(composio_mode="fake"), set)
    mail.send("candidate@example.com", "Your code", "Your Frontdesk verification code is 123456.")
    assert list(mail.outbox) == [
        {
            "to": "candidate@example.com",
            "subject": "Your code",
            "body": "Your Frontdesk verification code is 123456.",
        }
    ]


def test_platform_mail_finds_the_mailbox_by_address(monkeypatch):
    mail, _ = live_mail(
        monkeypatch,
        {
            "ca_other": ("someone", "gmail", "other@company.example"),
            "ca_main": ("someone", "outlook", "Accounts@Company.Example"),
        },
    )
    assert mail.mailbox() == {
        "provider": "outlook",
        "mailbox_address": MAIN_EMAIL,
        "composio_connected_account_id": "ca_main",
        "composio_user_id": "someone",
    }


def test_platform_mail_prefers_the_platform_user(monkeypatch):
    mail, _ = live_mail(
        monkeypatch,
        {
            "ca_first": ("someone", "gmail", MAIN_EMAIL),
            "ca_platform": ("frontdesk-platform", "outlook", MAIN_EMAIL),
        },
    )
    assert mail.mailbox()["composio_connected_account_id"] == "ca_platform"


def test_platform_mail_never_uses_a_tenant_inbox(monkeypatch):
    accounts = {"ca_tenant": ("frontdesk-platform", "gmail", MAIN_EMAIL)}
    mail, _ = live_mail(monkeypatch, accounts, {"ca_tenant"})
    with pytest.raises(AppError) as error:
        mail.mailbox()
    assert error.value.code == "PLATFORM_MAIL_NOT_CONNECTED"
    accounts["ca_platform"] = ("someone", "gmail", MAIN_EMAIL)
    assert mail.mailbox()["composio_connected_account_id"] == "ca_platform"


def test_platform_mail_explains_how_to_connect_a_missing_mailbox(monkeypatch):
    mail, _ = live_mail(monkeypatch, {"ca_other": ("someone", "gmail", "other@company.example")})
    with pytest.raises(AppError, match=f"Connect {MAIN_EMAIL} in Composio first") as error:
        mail.send("a@example.com", "Reset", "body")
    assert "Connected accounts" in error.value.message


def test_platform_mail_caches_and_finds_the_mailbox_again_when_revoked(monkeypatch):
    accounts = {"ca_old": ("frontdesk-platform", "gmail", MAIN_EMAIL)}
    mail, fake = live_mail(monkeypatch, accounts)
    mail.send("a@example.com", "Reset", "body")
    mail.send("b@example.com", "Reset", "body")
    assert fake.sent == ["ca_old", "ca_old"]
    assert fake.lists == 2  # one listing per toolkit, once
    fake.revoked.add("ca_old")
    accounts["ca_new"] = ("frontdesk-platform", "gmail", MAIN_EMAIL)
    mail.send("c@example.com", "Reset", "body")
    assert fake.sent == ["ca_old", "ca_old", "ca_new"]
    assert mail.mailbox()["composio_connected_account_id"] == "ca_new"


def test_platform_mail_does_not_resolve_in_fake_mode():
    mail = PlatformMail(settings(composio_mode="fake", main_email=MAIN_EMAIL), set)
    mail.send("a@example.com", "Reset", "body")
    assert mail.cached is None


@pytest.mark.parametrize(
    ("role", "read_only", "allowed"),
    [
        ("viewer", True, True),
        ("viewer", False, False),
        ("recruiter", False, True),
        ("admin", False, True),
    ],
)
def test_viewers_may_only_read_recruitment_data(role, read_only, allowed):
    tenant, user = uuid4(), uuid4()

    class Session:
        def get(self, model, key):
            return SimpleNamespace(
                id=key, name="Fictional", timezone="Asia/Kolkata", email="v@x.in"
            )

    class Tenancy:
        @contextmanager
        def scope(self, actor, tenant_id):
            yield Session()

        def membership(self, session, actor, tenant_id):
            return SimpleNamespace(id=uuid4(), role=role)

    actor = Principal(user, uuid4())
    if not allowed:
        with pytest.raises(AppError, match="Recruitment access"):
            recruiter_identity(Tenancy(), actor, tenant, read_only=read_only)
        return
    assert recruiter_identity(Tenancy(), actor, tenant, read_only=read_only).role == role
