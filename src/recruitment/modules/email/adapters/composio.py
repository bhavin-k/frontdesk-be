"""Composio access limited to the connected recruiting Gmail account."""

from base64 import urlsafe_b64encode
from email.message import EmailMessage
from re import fullmatch
from urllib.parse import quote, urlsplit

import httpx

from recruitment.common.models.database import Row
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError

COMPOSIO_API = "https://backend.composio.dev/api/v3.1"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
TEST_MAILBOX_ADDRESS = "screening-test@frontdesk.invalid"


def mailer(settings: Settings) -> "ComposioMailbox":
    value = settings.composio_api_key
    return ComposioMailbox(
        value.get_secret_value() if value else "", fake=settings.composio_mode == "fake"
    )


class ComposioMailbox:
    def __init__(self, key: str, *, fake: bool) -> None:
        self.key, self.fake = key, fake

    def request(self, method: str, path: str, body: Row | None = None) -> Row:
        if not self.key:
            raise AppError(
                "COMPOSIO_NOT_CONFIGURED", "Ask an administrator to configure Composio.", 503
            )
        try:
            with httpx.Client(timeout=25, follow_redirects=False) as client:
                response = client.request(
                    method,
                    COMPOSIO_API + path,
                    headers={"x-api-key": self.key},
                    json=body,
                )
                if response.status_code == 403 and path.startswith("/tool_router/session"):
                    raise AppError(
                        "COMPOSIO_SESSION_PERMISSION",
                        "The Composio project key needs Session management write access.",
                        409,
                    )
                if response.status_code == 403 and path.startswith("/trigger_instances/"):
                    raise AppError(
                        "COMPOSIO_TRIGGER_PERMISSION",
                        "The Composio project key needs write access to Gmail triggers.",
                        409,
                    )
                if response.status_code in {401, 403}:
                    raise AppError("MAILBOX_RECONNECT", "Reconnect the recruiting inbox.", 409)
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError):
            raise ProviderError("COMPOSIO_REQUEST", retryable=True) from None
        if not isinstance(result, dict):
            raise ProviderError("COMPOSIO_RESPONSE")
        return result

    def gmail(self, mailbox: Row, method: str, path: str, *, body: Row | None = None) -> Row:
        envelope = self.request(
            "POST",
            "/tools/execute/proxy",
            {
                "connected_account_id": mailbox["composio_connected_account_id"],
                "user_id": mailbox["composio_user_id"],
                "endpoint": GMAIL + path,
                "method": method,
                "body": body,
            },
        )
        status = envelope.get("status")
        data = envelope.get("data")
        if status in {401, 403}:
            raise AppError("MAILBOX_RECONNECT", "Reconnect the recruiting inbox.", 409)
        if not isinstance(status, int) or not isinstance(data, dict) or status >= 400:
            raise ProviderError(
                "COMPOSIO_UPSTREAM",
                retryable=status in {408, 429} or bool(isinstance(status, int) and status >= 500),
            )
        return data

    def connect_link(self, user_id: str, callback: str) -> tuple[str, str]:
        session = self.request(
            "POST",
            "/tool_router/session",
            {"user_id": user_id, "toolkits": {"enable": ["gmail"]}},
        ).get("session_id")
        if not isinstance(session, str) or not fullmatch(r"trs_[A-Za-z0-9_-]{1,120}", session):
            raise ProviderError("COMPOSIO_SESSION_RESPONSE")
        link = self.request(
            "POST",
            f"/tool_router/session/{session}/link",
            {"toolkit": "gmail", "callback_url": callback},
        )
        account_id, url = link.get("connected_account_id"), link.get("redirect_url")
        if not isinstance(account_id, str) or not fullmatch(r"ca_[A-Za-z0-9_-]{1,120}", account_id):
            raise ProviderError("COMPOSIO_LINK_RESPONSE")
        if not isinstance(url, str) or not valid_connect_url(url):
            raise ProviderError("COMPOSIO_LINK_RESPONSE")
        return account_id, url

    def verified_address(self, account_id: str, user_id: str) -> str:
        account = self.request("GET", "/connected_accounts/" + quote(account_id, safe=""))
        toolkit = account.get("toolkit")
        if (
            account.get("id") != account_id
            or account.get("user_id") != user_id
            or not isinstance(toolkit, dict)
            or toolkit.get("slug") != "gmail"
            or account.get("status") != "ACTIVE"
            or account.get("is_disabled")
        ):
            raise AppError(
                "MAILBOX_UNVERIFIED", "Gmail authorization could not be verified. Try again.", 409
            )
        profile = self.gmail(
            {"composio_connected_account_id": account_id, "composio_user_id": user_id},
            "GET",
            "/profile",
        )
        address = profile.get("emailAddress")
        if (
            not isinstance(address, str)
            or len(address) > 320
            or not fullmatch(r"[^\s@]+@[^\s@]+", address)
        ):
            raise ProviderError("GMAIL_PROFILE_RESPONSE")
        return address.casefold()

    def subscribe_to_inbox(self, account_id: str) -> None:
        if self.fake:
            return
        trigger = self.request(
            "POST",
            "/trigger_instances/GMAIL_NEW_GMAIL_MESSAGE/upsert",
            {"connected_account_id": account_id, "trigger_config": {}},
        )
        if not isinstance(trigger.get("trigger_id"), str):
            raise ProviderError("COMPOSIO_TRIGGER_RESPONSE")

    def send(self, mailbox: Row, message: Row, body: str) -> Row:
        if self.fake:
            thread = message["provider_thread_id"].replace("pending:", "fake-thread:", 1)
            return {"id": f"fake:{message['id']}", "threadId": thread}
        mime = EmailMessage()
        mime["To"] = message["to_address"]
        mime["From"] = mailbox["mailbox_address"]
        mime["Subject"] = message["subject"]
        mime["Message-ID"] = message["internet_message_id"]
        thread = message["provider_thread_id"]
        parent = message.get("in_reply_to")
        if parent:
            mime["In-Reply-To"] = parent
            mime["References"] = parent
        mime.set_content(body)
        raw = urlsafe_b64encode(mime.as_bytes()).decode("ascii")
        data: Row = {"raw": raw}
        if not thread.startswith("pending:"):
            data["threadId"] = thread
        return self.gmail(mailbox, "POST", "/messages/send", body=data)

    def reconcile(self, mailbox: Row, message: Row) -> Row | None:
        if self.fake:
            return None
        key = quote("in:sent rfc822msgid:" + message["internet_message_id"].strip("<>"), safe="")
        response = self.gmail(mailbox, "GET", f"/messages?q={key}&maxResults=2")
        matches = response.get("messages", [])
        return matches[0] if len(matches) == 1 else None


def valid_connect_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return (
            url.scheme == "https"
            and url.netloc in {"connect.composio.dev", "app.composio.dev"}
            and url.path.startswith("/link/")
        )
    except ValueError:
        return False
