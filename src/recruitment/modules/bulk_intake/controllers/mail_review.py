from typing import Annotated
from uuid import UUID

from fastapi import Query

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.modules.bulk_intake.services import mail_review


def incoming_emails(hr: HR, feature: Feature, offset: Annotated[int, Query(ge=0)] = 0) -> Row:
    return mail_review.incoming_emails(hr, feature.database, offset)


def reprocess(message_id: UUID, hr: HR, feature: Feature) -> Row:
    return mail_review.reprocess(message_id, hr, feature.database)


def clear_mail(hr: HR, feature: Feature) -> Row:
    return mail_review.clear_mail(hr, feature.database)
