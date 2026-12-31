"""Only a connection Composio confirms as expired asks HR to reconnect an inbox."""

import httpx
import pytest

from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.email.adapters import composio
from recruitment.modules.email.adapters.composio import AUTH_UNCONFIRMED, ComposioMailbox
from recruitment.modules.email.adapters.outlook import cursor_path

MAILBOX = {"composio_connected_account_id": "ca_inbox", "composio_user_id": "workspace"}


def composio_serving(monkeypatch, *, upstream: int, account: str, key_status: int = 200):
    def handle(request: httpx.Request) -> httpx.Response:
        if key_status != 200:
            return httpx.Response(key_status, json={})
        if request.url.path.endswith("/connected_accounts/ca_inbox"):
            return httpx.Response(200, json={"id": "ca_inbox", "status": account})
        return httpx.Response(200, json={"status": upstream, "data": {"error": "denied"}})

    real, transport = httpx.Client, httpx.MockTransport(handle)
    monkeypatch.setattr(
        composio.httpx, "Client", lambda **options: real(transport=transport, **options)
    )


@pytest.mark.parametrize("upstream", [401, 403])
def test_rejection_of_an_active_connection_is_retried_not_flagged(monkeypatch, upstream):
    composio_serving(monkeypatch, upstream=upstream, account="ACTIVE")
    with pytest.raises(ProviderError) as error:
        ComposioMailbox("fictional", fake=False).gmail(MAILBOX, "GET", "/messages")
    assert error.value.code == AUTH_UNCONFIRMED and error.value.retryable


@pytest.mark.parametrize("account", ["EXPIRED", "INACTIVE"])
def test_rejection_of_an_expired_connection_asks_for_reconnect(monkeypatch, account):
    composio_serving(monkeypatch, upstream=401, account=account)
    with pytest.raises(AppError) as error:
        ComposioMailbox("fictional", fake=False).gmail(MAILBOX, "GET", "/messages")
    assert error.value.code == "MAILBOX_RECONNECT"


def test_a_rejected_composio_key_is_not_an_inbox_problem(monkeypatch):
    composio_serving(monkeypatch, upstream=200, account="ACTIVE", key_status=401)
    with pytest.raises(AppError) as error:
        ComposioMailbox("fictional", fake=False).gmail(MAILBOX, "GET", "/messages")
    assert error.value.code == "COMPOSIO_NOT_AUTHORIZED"


def test_personal_outlook_delta_links_are_kept():
    link = "https://graph.microsoft.com/v1.0/me/mailFolders('inbox')/messages/delta?$deltatoken=t"
    assert cursor_path(link) == "/me/mailFolders('inbox')/messages/delta?$deltatoken=t"
    with pytest.raises(ProviderError):
        cursor_path("https://graph.microsoft.com/v1.0/me/messages/other?x=1")
