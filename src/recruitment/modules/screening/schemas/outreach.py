from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import UUID4, Field

from recruitment.modules.document_processing.schemas.documents import Contract


class MailboxConnectionCallback(Contract):
    state: UUID4


class SendScreeningInvite(Contract):
    application_id: UUID


class BookScreening(Contract):
    starts_at: datetime
    phone: str = Field(min_length=1, max_length=32)
    consent: Literal[True]
