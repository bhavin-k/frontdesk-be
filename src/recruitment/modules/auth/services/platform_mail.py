"""Account email (verification, password reset) from the one platform-owned Composio mailbox."""

import logging
from collections import deque
from collections.abc import Callable
from email.utils import make_msgid
from threading import Lock
from uuid import uuid4

from sqlalchemy import text

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase
from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.email.adapters.composio import REJECTED, mailer

logger = logging.getLogger(__name__)
FAKE_OUTBOX_SIZE = 50
PLATFORM_USER = "frontdesk-platform"
PROVIDERS = ("gmail", "outlook")


class PlatformMail:
    def __init__(self, settings: Settings, tenant_account_ids: Callable[[], set[str]]) -> None:
        self.settings = settings
        self.tenant_account_ids = tenant_account_ids
        self.adapter = mailer(settings)
        # Fake mode keeps recent messages so local runs and tests can follow the links.
        self.outbox: deque[Row] = deque(maxlen=FAKE_OUTBOX_SIZE)
        self.cached: Row | None = None
        self.lock = Lock()

    def send(self, to: str, subject: str, body: str) -> None:
        if self.adapter.fake:
            self.outbox.append({"to": to, "subject": subject, "body": body})
            logger.info("platform_mail.fake to=%s subject=%s\n%s", to, subject, body)
            return
        mailbox = self.mailbox()
        try:
            self.deliver(mailbox, to, subject, body)
        except (AppError, ProviderError) as exc:
            # Both mean nothing was sent, so the mailbox may be gone; find it again once.
            if exc.code not in {"MAILBOX_RECONNECT", REJECTED} or getattr(exc, "retryable", False):
                raise
            with self.lock:
                if self.cached is mailbox:
                    self.cached = None
            self.deliver(self.mailbox(), to, subject, body)

    def deliver(self, mailbox: Row, to: str, subject: str, body: str) -> None:
        message_id = uuid4()
        self.adapter.send(
            mailbox,
            {
                "id": message_id,
                "to_address": to,
                "subject": subject,
                "internet_message_id": make_msgid(
                    domain=mailbox["mailbox_address"].rpartition("@")[2]
                ),
                "provider_thread_id": f"pending:{message_id}",
            },
            body,
        )

    def mailbox(self) -> Row:
        with self.lock:
            if self.cached is None:
                self.cached = self.resolve()
            return self.cached

    def resolve(self) -> Row:
        """Find the connected account whose mailbox is main_email, other than tenant inboxes."""
        wanted = self.settings.main_email.strip().casefold()
        if not wanted:
            raise self.not_connected()
        tenant_accounts = self.tenant_account_ids()
        candidates = [
            {**account, "provider": provider}
            for provider in PROVIDERS
            for account in self.adapter.connected_accounts(provider)
            if account["id"] not in tenant_accounts
        ]
        # Checked first, so the platform user wins when several accounts share the address.
        candidates.sort(key=lambda account: account["user_id"] != PLATFORM_USER)
        for account in candidates:
            try:
                address = self.adapter.verified_address(
                    account["id"], account["user_id"], account["provider"]
                )
            except AppError:
                continue
            except ProviderError as exc:
                if exc.retryable:
                    raise
                continue
            if address == wanted:
                logger.info("platform_mail.mailbox account=%s", account["id"])
                return {
                    "provider": account["provider"],
                    "mailbox_address": address,
                    "composio_connected_account_id": account["id"],
                    "composio_user_id": account["user_id"],
                }
        raise self.not_connected()

    def not_connected(self) -> AppError:
        return AppError(
            "PLATFORM_MAIL_NOT_CONNECTED",
            f"Connect {self.settings.main_email or 'the main email'} in Composio first "
            "(Gmail or Outlook auth config, Connected accounts).",
            503,
        )


TENANT_ACCOUNTS = (
    "SELECT composio_connected_account_id FROM frontdesk.mailbox_connections "
    "WHERE composio_connected_account_id IS NOT NULL"
)


def auth_tenant_accounts(db: Database) -> Callable[[], set[str]]:
    """Tenant inbox accounts, read with the sign-in role the API runs account email as."""

    def read() -> set[str]:
        with db.transaction(db.auth) as session:
            return set(session.scalars(text(TENANT_ACCOUNTS)))

    return read


def shared_tenant_accounts(database: SharedDatabase) -> Callable[[], set[str]]:
    def read() -> set[str]:
        with database.transaction() as connection:
            rows = connection.execute(TENANT_ACCOUNTS).fetchall()
        return {row["composio_connected_account_id"] for row in rows}

    return read
