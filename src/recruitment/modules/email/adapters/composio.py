"""Composio access to connected recruiting mailboxes."""

from base64 import urlsafe_b64encode
from email.message import EmailMessage
from re import fullmatch
from threading import BoundedSemaphore
from urllib.parse import quote, urlencode, urlsplit

import httpx

from recruitment.common.models.database import Row
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.email.services.templates import candidate_subject

COMPOSIO_API = "https://backend.composio.dev/api/v3.1"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
OUTLOOK = "https://graph.microsoft.com/v1.0"
INBOX_TRIGGERS = {"gmail": "GMAIL_NEW_GMAIL_MESSAGE", "outlook": "OUTLOOK_MESSAGE_TRIGGER"}
TEST_MAILBOX_ADDRESS = "screening-test@frontdesk.invalid"
# A 4xx means the provider did nothing, so a send can be repeated; other failures may have sent.
REJECTED = "COMPOSIO_REJECTED"
RETRY_LATER = {408, 429}
# Gmail and Graph also answer 403 for temporary rate limits, so these alone prove nothing.
AUTH_REJECTED = {401, 403}
# Composio said the connection is fine, yet the mail provider refused it.
AUTH_UNCONFIRMED = "MAILBOX_AUTH_UNCONFIRMED"
# Caps Composio calls per process so scaled-up email workers stay inside its rate limit.
MAX_CONCURRENT_REQUESTS = 4
REQUEST_SLOTS = BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
ACCOUNTS_PAGE_SIZE = 100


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
            with REQUEST_SLOTS, httpx.Client(timeout=25, follow_redirects=False) as client:
                response = client.request(
                    method,
                    COMPOSIO_API + path,
                    headers={"x-api-key": self.key},
                    json=body,
                )
                if method == "DELETE" and response.status_code in {204, 404}:
                    return {}
                if response.status_code == 403 and path.startswith("/tool_router/session"):
                    raise AppError(
                        "COMPOSIO_SESSION_PERMISSION",
                        "The Composio project key needs Session management write access.",
                        409,
                    )
                if response.status_code == 403 and path.startswith("/trigger_instances/"):
                    raise AppError(
                        "COMPOSIO_TRIGGER_PERMISSION",
                        "The Composio project key needs write access to email triggers.",
                        409,
                    )
                if response.status_code in AUTH_REJECTED:
                    raise AppError(
                        "COMPOSIO_NOT_AUTHORIZED",
                        "Ask an administrator to check the Composio API key.",
                        503,
                    )
                if 400 <= response.status_code < 500:
                    raise ProviderError(REJECTED, retryable=response.status_code in RETRY_LATER)
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError):
            raise ProviderError("COMPOSIO_REQUEST", retryable=True) from None
        if not isinstance(result, dict):
            raise ProviderError("COMPOSIO_RESPONSE")
        return result

    def gmail(self, mailbox: Row, method: str, path: str, *, body: Row | None = None) -> Row:
        return self.proxy(mailbox, method, GMAIL + path, body=body)

    def outlook(self, mailbox: Row, method: str, path: str, *, body: Row | None = None) -> Row:
        return self.proxy(mailbox, method, OUTLOOK + path, body=body)

    def proxy(self, mailbox: Row, method: str, endpoint: str, *, body: Row | None) -> Row:
        parameters = []
        if endpoint.startswith(OUTLOOK):
            parameters = [
                {
                    "name": "Prefer",
                    "value": 'IdType="ImmutableId", outlook.body-content-type="text"',
                    "type": "header",
                }
            ]
        try:
            envelope = self.request(
                "POST",
                "/tools/execute/proxy",
                {
                    "connected_account_id": mailbox["composio_connected_account_id"],
                    "user_id": mailbox["composio_user_id"],
                    "endpoint": endpoint,
                    "method": method,
                    "body": body,
                    "parameters": parameters,
                },
            )
        except ProviderError as error:
            # Composio refuses to run tools for an expired connection.
            if error.code == REJECTED and not error.retryable and not self.connected(mailbox):
                raise reconnect() from None
            raise
        status = envelope.get("status")
        data = envelope.get("data")
        if status in AUTH_REJECTED:
            if not self.connected(mailbox):
                raise reconnect()
            raise ProviderError(AUTH_UNCONFIRMED, retryable=True)
        if status == 410 and endpoint.startswith(OUTLOOK) and "/messages/delta" in endpoint:
            raise AppError("OUTLOOK_SYNC_EXPIRED", "The Outlook sync cursor expired.", 409)
        if status in {202, 204} and not isinstance(data, dict):
            return {}
        if isinstance(status, int) and 400 <= status < 500:
            raise ProviderError(REJECTED, retryable=status in RETRY_LATER)
        if not isinstance(status, int) or not isinstance(data, dict) or status >= 400:
            raise ProviderError(
                "COMPOSIO_UPSTREAM", retryable=bool(isinstance(status, int) and status >= 500)
            )
        return data

    def connected(self, mailbox: Row) -> bool:
        """Ask Composio whether the mailbox's connection still works."""
        account_id = mailbox["composio_connected_account_id"]
        try:
            account = self.request("GET", "/connected_accounts/" + quote(account_id, safe=""))
        except ProviderError as error:
            if error.code == REJECTED and not error.retryable:
                return False
            raise
        return (
            account.get("id") == account_id
            and account.get("status") == "ACTIVE"
            and not account.get("is_disabled")
        )

    def connect_link(
        self, user_id: str, callback: str, provider: str = "gmail", auth_config: str = ""
    ) -> tuple[str, str]:
        config: Row = {"user_id": user_id, "toolkits": {"enable": [provider]}}
        if auth_config:
            config["auth_configs"] = {provider: auth_config}
        session = self.request(
            "POST",
            "/tool_router/session",
            config,
        ).get("session_id")
        if not isinstance(session, str) or not fullmatch(r"trs_[A-Za-z0-9_-]{1,120}", session):
            raise ProviderError("COMPOSIO_SESSION_RESPONSE")
        link = self.request(
            "POST",
            f"/tool_router/session/{session}/link",
            {"toolkit": provider, "callback_url": callback},
        )
        account_id, url = link.get("connected_account_id"), link.get("redirect_url")
        if not isinstance(account_id, str) or not fullmatch(r"ca_[A-Za-z0-9_-]{1,120}", account_id):
            raise ProviderError("COMPOSIO_LINK_RESPONSE")
        if not isinstance(url, str) or not valid_connect_url(url):
            raise ProviderError("COMPOSIO_LINK_RESPONSE")
        return account_id, url

    def connected_accounts(self, toolkit: str) -> list[Row]:
        """Active connected accounts of one toolkit, across every Composio user of the project."""
        accounts: list[Row] = []
        query = {"toolkit_slugs": toolkit, "statuses": "ACTIVE", "limit": ACCOUNTS_PAGE_SIZE}
        while True:
            page = self.request("GET", "/connected_accounts?" + urlencode(query))
            items, cursor = page.get("items"), page.get("next_cursor")
            if not isinstance(items, list):
                raise ProviderError("COMPOSIO_RESPONSE")
            accounts += [
                {"id": item["id"], "user_id": item["user_id"]}
                for item in items
                if isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and isinstance(item.get("user_id"), str)
                and item.get("status") == "ACTIVE"
                and not item.get("is_disabled")
            ]
            if not isinstance(cursor, str) or not cursor or cursor == query.get("cursor"):
                return accounts
            query["cursor"] = cursor

    def verified_address(self, account_id: str, user_id: str, provider: str = "gmail") -> str:
        account = self.request("GET", "/connected_accounts/" + quote(account_id, safe=""))
        toolkit = account.get("toolkit")
        if (
            account.get("id") != account_id
            or account.get("user_id") != user_id
            or not isinstance(toolkit, dict)
            or toolkit.get("slug") != provider
            or account.get("status") != "ACTIVE"
            or account.get("is_disabled")
        ):
            raise AppError(
                "MAILBOX_UNVERIFIED", "Email authorization could not be verified. Try again.", 409
            )
        mailbox = {"composio_connected_account_id": account_id, "composio_user_id": user_id}
        if provider == "outlook":
            profile = self.outlook(mailbox, "GET", "/me?$select=mail,userPrincipalName")
            address = profile.get("mail") or profile.get("userPrincipalName")
        else:
            profile = self.gmail(mailbox, "GET", "/profile")
            address = profile.get("emailAddress")
        if (
            not isinstance(address, str)
            or len(address) > 320
            or not fullmatch(r"[^\s@]+@[^\s@]+", address)
        ):
            raise ProviderError("MAILBOX_PROFILE_RESPONSE")
        return address.casefold()

    def subscribe_to_inbox(self, account_id: str, provider: str = "gmail") -> str | None:
        if self.fake:
            return None
        trigger = self.request(
            "POST",
            f"/trigger_instances/{INBOX_TRIGGERS[provider]}/upsert",
            {"connected_account_id": account_id, "trigger_config": {}},
        )
        trigger_id = trigger.get("trigger_id")
        if not isinstance(trigger_id, str):
            raise ProviderError("COMPOSIO_TRIGGER_RESPONSE")
        return trigger_id

    def disconnect(self, account_id: str) -> None:
        self.request("DELETE", "/connected_accounts/" + quote(account_id, safe=""))

    def send(self, mailbox: Row, message: Row, body: str) -> Row:
        # Jobs queued before the subject change can still carry the original thread title.
        message = {**message, "subject": candidate_subject(message["subject"])}
        if self.fake:
            thread = message["provider_thread_id"].replace("pending:", "fake-thread:", 1)
            return {"id": f"fake:{message['id']}", "threadId": thread}
        if mailbox.get("provider") == "outlook":
            from recruitment.modules.email.adapters.outlook import send

            return send(self, mailbox, message, body)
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
        from recruitment.modules.email.services.templates import frontdesk_email

        mime.add_alternative(frontdesk_email(message["subject"], body), subtype="html")
        raw = urlsafe_b64encode(mime.as_bytes()).decode("ascii")
        data: Row = {"raw": raw}
        if not thread.startswith("pending:"):
            data["threadId"] = thread
        return self.gmail(mailbox, "POST", "/messages/send", body=data)

    def reconcile(self, mailbox: Row, message: Row) -> Row | None:
        if self.fake:
            return None
        if mailbox.get("provider") == "outlook":
            from recruitment.modules.email.adapters.outlook import reconcile

            return reconcile(self, mailbox, message)
        key = quote("in:sent rfc822msgid:" + message["internet_message_id"].strip("<>"), safe="")
        response = self.gmail(mailbox, "GET", f"/messages?q={key}&maxResults=2")
        matches = response.get("messages", [])
        return matches[0] if len(matches) == 1 else None


def reconnect() -> AppError:
    return AppError("MAILBOX_RECONNECT", "Reconnect the recruiting inbox.", 409)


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
