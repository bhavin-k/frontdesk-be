from datetime import datetime
from typing import Literal

from pydantic import UUID4, EmailStr, Field

from recruitment.modules.document_processing.schemas.documents import Contract


class MailboxConnectionCallback(Contract):
    state: UUID4
    provider: Literal["gmail", "outlook"] = "gmail"


class ConnectMailbox(Contract):
    provider: Literal["gmail", "outlook"] = "gmail"
    shared_address: EmailStr | None = None


class SelectMailbox(Contract):
    mailbox_id: UUID4


class SendScreeningInvite(Contract):
    replace_test: bool = False


class BookScreening(Contract):
    starts_at: datetime
    phone: str = Field(min_length=1, max_length=32)
    consent: Literal[True]
