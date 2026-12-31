"""Account email (verification, password reset) from the one platform-owned Composio mailbox."""

import logging
from collections import deque
from email.utils import make_msgid
from uuid import uuid4

from recruitment.common.models.database import Row
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.email.adapters.composio import mailer

logger = logging.getLogger(__name__)
FAKE_OUTBOX_SIZE = 50


class PlatformMail:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.adapter = mailer(settings)
        # Fake mode keeps recent messages so local runs and tests can follow the links.
        self.outbox: deque[Row] = deque(maxlen=FAKE_OUTBOX_SIZE)
        self.sender: str | None = None

    def send(self, to: str, subject: str, body: str) -> None:
        if self.adapter.fake:
            self.outbox.append({"to": to, "subject": subject, "body": body})
            logger.info("platform_mail.fake to=%s subject=%s\n%s", to, subject, body)
            return
        mailbox, message_id = self.mailbox(), uuid4()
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
        settings = self.settings
        account, user = settings.platform_composio_account_id, settings.platform_composio_user_id
        if not account or not user:
            raise AppError(
                "PLATFORM_MAIL_NOT_CONFIGURED", "Account email is temporarily unavailable.", 503
            )
        provider = settings.platform_composio_provider
        if self.sender is None:
            # One lookup per process also proves the connection is still active.
            self.sender = self.adapter.verified_address(account, user, provider)
        return {
            "provider": provider,
            "mailbox_address": self.sender,
            "composio_connected_account_id": account,
            "composio_user_id": user,
        }
