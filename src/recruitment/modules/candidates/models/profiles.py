from contextlib import suppress
from uuid import UUID

import phonenumbers
from email_validator import EmailNotValidError, validate_email

from recruitment.common.models.database import Connection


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


def extend_retention(connection: Connection, tenant: UUID, candidate: UUID) -> None:
    """Restart the retention clock for active candidates, reviving expired records."""
    connection.execute(
        """UPDATE frontdesk.candidates c SET updated_at=now(),
                  retention_expires_at=GREATEST(c.retention_expires_at,
                      now() + t.candidate_retention_days * interval '1 day')
           FROM frontdesk.tenants t
           WHERE t.id=c.tenant_id AND c.tenant_id=%s AND c.id=%s
             AND c.retention_expires_at IS NOT NULL AND c.redacted_at IS NULL""",
        (tenant, candidate),
    )
