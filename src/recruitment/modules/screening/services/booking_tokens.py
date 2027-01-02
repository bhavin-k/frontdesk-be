from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from uuid import UUID
from zoneinfo import ZoneInfo

from recruitment.core.errors import AppError
from recruitment.modules.company.models.workspace_rules import ScreeningHours

IST = ZoneInfo("Asia/Kolkata")
SLOT_DURATION = timedelta(minutes=30)
INVITE_LIFETIME = timedelta(days=7)
CONSENT_VERSION = "ai-screening-audio-v1"
CONSENT_NOTICE = (
    "Frontdesk will call you using an AI interviewer and keep the call recording, transcript "
    "and screening answers for the recruiting team. You can decline or withdraw consent."
)


def booking_token(secret: str, screening: UUID, expiry: datetime) -> str:
    value = f"{screening.hex}.{int(expiry.timestamp())}"
    mac = digest(secret.encode(), f"frontdesk-booking:{value}".encode(), "sha256").hex()
    return f"{value}.{mac}"


def token_hash(token: str) -> bytes:
    return sha256(token.encode()).digest()


def validate_token(secret: str, token: str) -> UUID:
    if len(token) > 125:
        raise invalid_token()
    try:
        key, until, _ = token.split(".")
        screening = UUID(hex=key)
        deadline = datetime.fromtimestamp(int(until), UTC)
    except (ValueError, OverflowError, OSError):
        raise invalid_token() from None
    if deadline <= datetime.now(UTC) or not compare_digest(
        booking_token(secret, screening, deadline), token
    ):
        raise invalid_token()
    return screening


def invalid_token() -> AppError:
    return AppError("BOOKING_LINK_INVALID", "This booking link is invalid or expired.", 404)


def candidate_slots(now: datetime, expiry: datetime, hours: ScreeningHours) -> list[datetime]:
    today = now.astimezone(IST).date()
    slots = []
    for offset in range(INVITE_LIFETIME.days):
        day = today + timedelta(days=offset)
        if day.weekday() not in hours.days:
            continue
        for minutes in range(hours.start, hours.end, SLOT_DURATION // timedelta(minutes=1)):
            start = datetime(day.year, day.month, day.day, tzinfo=IST) + timedelta(minutes=minutes)
            if now + timedelta(minutes=15) <= start < expiry:
                slots.append(start.astimezone(UTC))
    return slots
