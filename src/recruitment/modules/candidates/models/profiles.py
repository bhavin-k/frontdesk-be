from contextlib import suppress

import phonenumbers
from email_validator import EmailNotValidError, validate_email


def normalize_email(value: str) -> str:
    if value:
        with suppress(EmailNotValidError):
            return validate_email(value, check_deliverability=False).normalized.casefold()
    return ""


def normalize_phone(value: str, region: str | None = "IN") -> str:
    if value:
        try:
            parsed = phonenumbers.parse(value, region)
            if phonenumbers.is_valid_number(parsed):
                return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        except phonenumbers.NumberParseException:
            pass
    return ""
