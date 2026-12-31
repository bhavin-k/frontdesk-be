"""Collect only the contact and opening requirements still missing from a screening."""

import re
from uuid import UUID

import phonenumbers
from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.modules.candidates.models.profiles import normalize_phone
from recruitment.modules.document_processing.services.processor import normalized, prompt
from recruitment.modules.screening.schemas.information import InformationAnswers, InformationField

FIELD_REQUESTS: dict[InformationField, str] = {
    "full_name": "Your full name",
    "phone": "Your Indian mobile number with the +91 country code",
    "current_city": "Your current city",
    "current_state": "Your current state or region",
    "notice_period": "Your notice period or earliest available start date",
    "expected_salary": "Your expected compensation, including currency and pay period",
    "relocation": "Whether you would be willing to relocate for this role",
    "work_mode": "Your work-mode preference (on-site, hybrid, or remote)",
}
MAX_INFORMATION_FOLLOW_UPS = 3
MAX_SOURCE_CHARS = 12_000
MOBILE_TYPES = frozenset(
    {phonenumbers.PhoneNumberType.MOBILE, phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE}
)
QUOTED_REPLY = re.compile(
    r"(?mi)^(?:\s*>|On [^\r\n]+ wrote:\s*$|From:\s|---+ ?Original Message|-- $)"
)


def indian_phone(value: str | None) -> str:
    """Return the E.164 form of an Indian mobile number; the screening call needs a mobile."""
    phone = normalize_phone(value or "")
    if not re.fullmatch(r"\+91[0-9]{10}", phone):
        return ""
    return phone if phonenumbers.number_type(phonenumbers.parse(phone)) in MOBILE_TYPES else ""


def mask_phone(phone: str) -> str:
    """Show enough of a +91 number for the candidate to recognise it: +91 98•••••210."""
    digits = phone.removeprefix("+91")
    return f"+91 {digits[:2]}{'•' * 5}{digits[-3:]}"


def requested_details(candidate: Row) -> list[InformationField]:
    requested = set(candidate["screening_information_fields"])
    if not candidate["full_name"]:
        requested.add("full_name")
    if not indian_phone(candidate["phone_e164"]) and not indian_phone(candidate["resume_phone"]):
        requested.add("phone")
    return [field for field in FIELD_REQUESTS if field in requested]


def authored_reply(text: str) -> str:
    return QUOTED_REPLY.split(text, maxsplit=1)[0].strip()


def extract_answers(
    sarvam: SarvamDocuments, fields: list[InformationField], source: str
) -> dict[InformationField, str]:
    text = source[:MAX_SOURCE_CHARS]
    if not fields or not text.strip():
        return {}
    result = sarvam.generate(
        InformationAnswers,
        prompt("screening-information-v1.txt"),
        [data_part({"requested_fields": fields, "candidate_text": text})],
        max_tokens=2048,
    )
    return verified_answers(result, fields, text)


def verified_answers(
    result: InformationAnswers, fields: list[InformationField], text: str
) -> dict[InformationField, str]:
    source = normalized(text)
    options: dict[InformationField, set[str]] = {}
    for item in result.answers:
        value, quote = normalized(item.value), normalized(item.quote)
        if item.field not in fields or not value or not quote or quote not in source:
            continue
        candidate_value = " ".join(item.value.split())
        if value not in quote:
            if item.field != "relocation" or value not in {"yes", "no"} or len(quote) > 160:
                continue
            candidate_value = " ".join(item.quote.split())
        if item.field == "phone":
            candidate_value = indian_phone(candidate_value)
        elif item.field == "full_name" and not any(char.isalpha() for char in candidate_value):
            continue
        if candidate_value:
            options.setdefault(item.field, set()).add(candidate_value)
    return {field: next(iter(values)) for field, values in options.items() if len(values) == 1}


def request_body(fields: list[InformationField]) -> str:
    requests = "\n".join(f"- {FIELD_REQUESTS[field]}" for field in fields)
    return f"Before we can share your screening booking link, please reply with:\n\n{requests}"


def require_review(connection: Connection, tenant: UUID, candidate: UUID, phone: str) -> bool:
    decision = connection.execute(
        """SELECT status FROM frontdesk.phone_reviews WHERE tenant_id=%s AND candidate_id=%s
          AND phone=%s""",
        (tenant, candidate, phone),
    ).fetchone()
    if decision and decision["status"] in {"allowed", "rejected"}:
        return bool(decision["status"] == "rejected")
    if not phone_is_shared(connection, tenant, candidate, phone):
        return False
    created = connection.execute(
        """INSERT INTO frontdesk.phone_reviews(tenant_id,candidate_id,phone,status)
           VALUES (%s,%s,%s,'pending') ON CONFLICT DO NOTHING RETURNING candidate_id""",
        (tenant, candidate, phone),
    ).fetchone()
    if created:
        connection.execute(
            """INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id)
               VALUES (%s,'Shared phone number needs review',
                 (SELECT id FROM frontdesk.applications WHERE tenant_id=%s AND candidate_id=%s
                  ORDER BY updated_at DESC LIMIT 1))""",
            (tenant, tenant, candidate),
        )
    return True


def phone_is_shared(connection: Connection, tenant: UUID, candidate: UUID, phone: str) -> bool:
    return bool(
        connection.execute(
            """SELECT 1 FROM frontdesk.candidates WHERE tenant_id=%s AND phone_e164=%s AND id<>%s
             AND (retention_expires_at IS NULL OR retention_expires_at>now()) LIMIT 1""",
            (tenant, phone, candidate),
        ).fetchone()
    )


def open_information_handoff(connection: Connection, tenant: UUID, screening: UUID) -> None:
    connection.execute(
        """UPDATE frontdesk.screenings SET handoff_reason='other',handoff_status='open',
                  updated_at=now() WHERE tenant_id=%s AND id=%s AND handoff_status IS NULL""",
        (tenant, screening),
    )


def save_answers(
    connection: Connection, tenant: UUID, thread: Row, answers: dict[InformationField, str]
) -> bool:
    answers = {
        field: value for field, value in answers.items() if field in thread["information_pending"]
    }
    phone = answers.get("phone")
    if (
        phone
        and connection.execute(
            """SELECT 1 FROM frontdesk.candidates WHERE tenant_id=%s AND id=%s AND
              pending_phone IS NOT NULL""",
            (tenant, thread["candidate_id"]),
        ).fetchone()
    ):
        return False
    if phone and require_review(connection, tenant, thread["candidate_id"], phone):
        return False
    if phone or answers.get("full_name"):
        connection.execute(
            """UPDATE frontdesk.candidates SET full_name=coalesce(full_name,%s),
                      phone_e164=coalesce(%s,phone_e164),
                      phone_confirmed_at=CASE WHEN %s::text IS NOT NULL THEN now()
                                              ELSE phone_confirmed_at END,updated_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (answers.get("full_name"), phone, phone, tenant, thread["candidate_id"]),
        )
    thread["information_pending"] = [
        field for field in thread["information_pending"] if field not in answers
    ]
    connection.execute(
        """UPDATE frontdesk.screenings SET information_pending=%s,information_answers=
                  information_answers || %s,information_prepared=true,updated_at=now()
           WHERE tenant_id=%s AND id=%s""",
        (thread["information_pending"], Jsonb(answers), tenant, thread["id"]),
    )
    return True
