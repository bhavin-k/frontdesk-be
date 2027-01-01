from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.candidates.models.profiles import extend_retention
from recruitment.modules.company.models.workspace_rules import ScreeningHours
from recruitment.modules.screening.schemas.outreach import BookScreening
from recruitment.modules.screening.services.booking_tokens import (
    CONSENT_NOTICE,
    CONSENT_VERSION,
    IST,
    SLOT_DURATION,
    candidate_slots,
    invalid_token,
    token_hash,
    validate_token,
)
from recruitment.modules.screening.services.information import indian_phone, require_review
from recruitment.modules.screening.services.outreach import (
    candidate_thread,
    enqueue_message,
    secret,
)

VOICE_SUMMARY_LIMIT = 4000
VOICE_PROMPTS = {
    "voice_guardrails": "voice_guardrails.md",
    "outbound_screening_flows": "live.md",
    "frp_acknowledgements": "frp_acknowledgements.md",
    "grade_screening": "grade_screening.md",
    "summarize_screening": "summarize_screening.md",
    "translate_screening": "translate_screening.md",
}
VOICE_PROMPT_DIRECTORY = Path("voice_agent/src/voice_agent/prompts")
SCREENING_REMINDER_LEAD = timedelta(minutes=5)
# The voice agent's default too (voice_catalogue.py), shown until a company picks a voice.
DEFAULT_VOICE: Row = {
    "provider": "sarvam",
    "model": "bulbul:v4-flash",
    "voice": "ishita_enhi_customer",
    "languages": ["en-IN"],
    "listening_model": "saaras:v4",
    "thinking_model": "sarvam-105b-conversations",
}
# Frontdesk picks the models that score answers, so results stay comparable between companies.
SCORING_MODELS = {
    "frp": "sarvam-105b",
    "grader": "glm5.3",
}


def resolve(connection: Connection, settings: Settings, token: str) -> Row:
    screening = validate_token(secret(settings), token)
    row = connection.execute(
        """SELECT s.tenant_id,s.id,s.application_id,s.status,s.booking_token_expires_at,
                  s.reschedule_count,o.title,c.phone_e164,s.candidate_id,c.pending_phone
           FROM frontdesk.screenings s
           JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(s.tenant_id,s.opening_id)
           JOIN frontdesk.applications a ON (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
           WHERE s.id=%s AND s.booking_token_hash=%s AND s.booking_token_expires_at>now()
             AND s.status IN ('invited','booked','awaiting_rebooking')
             AND s.information_prepared AND cardinality(s.information_pending)=0
             AND s.question_set_id IS NOT NULL AND a.automation_paused_at IS NULL
             AND o.status='open' AND a.stage IN ('shortlisted','screening')
             AND c.email_opt_out_at IS NULL
             AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
             AND EXISTS (SELECT FROM frontdesk.email_messages m WHERE m.tenant_id=s.tenant_id
                         AND m.thread_id=s.email_thread_id AND m.kind='invite'
                         AND m.delivery_status='sent')""",
        (screening, token_hash(token)),
    ).fetchone()
    if not row:
        raise invalid_token()
    return row


def booking_status(connection: Connection, tenant: UUID, screening: UUID) -> Row | None:
    return connection.execute(
        """SELECT id,starts_at,ends_at FROM frontdesk.screening_bookings
           WHERE tenant_id=%s AND screening_id=%s AND status='booked'""",
        (tenant, screening),
    ).fetchone()


def test_slot(settings: Settings, row: Row, now: datetime) -> datetime | None:
    start = settings.screening_test_slot
    if (
        start is not None
        and settings.local_docker
        and settings.environment != "production"
        and settings.ats_dial_enabled
        and settings.screening_test_numbers
        and settings.screening_test_application_id == str(row["application_id"])
        and now < start < row["booking_token_expires_at"]
    ):
        return start
    return None


def conflicts(start: datetime, item: Row) -> bool:
    gap = timedelta(minutes=5) if item["same_contact"] else timedelta()
    return bool(start < item["ends_at"] + gap and start + SLOT_DURATION + gap > item["starts_at"])


def open_slots(
    connection: Connection, row: Row, now: datetime, extra: datetime | None = None
) -> list[datetime]:
    expiry = row["booking_token_expires_at"]
    gap = timedelta(minutes=5)
    taken = connection.execute(
        """SELECT b.starts_at,b.ends_at,(s.candidate_id=%s OR c.phone_e164=%s) AS same_contact
           FROM frontdesk.screening_bookings b JOIN frontdesk.screenings s
             ON (s.tenant_id,s.id)=(b.tenant_id,b.screening_id)
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
           WHERE b.tenant_id=%s AND b.status IN ('booked','completed') AND b.screening_id<>%s
             AND b.ends_at>%s AND b.starts_at<%s""",
        (
            row["candidate_id"],
            row.get("pending_phone") or row["phone_e164"],
            row["tenant_id"],
            row["id"],
            now - gap,
            expiry + gap,
        ),
    ).fetchall()
    tenant = connection.execute(
        "SELECT settings->'screening_hours' AS hours FROM frontdesk.tenants WHERE id=%s",
        (row["tenant_id"],),
    ).fetchone()
    if not tenant:
        raise invalid_token()
    slots = candidate_slots(now, expiry, ScreeningHours.model_validate(tenant["hours"] or {}))
    if extra is not None and extra not in slots:
        slots.insert(0, extra)
    return [start for start in slots if not any(conflicts(start, item) for item in taken)]


def preview(database: SharedDatabase, settings: Settings, token: str) -> Row:
    with database.transaction() as connection:
        row = resolve(connection, settings, token)
        booking = booking_status(connection, row["tenant_id"], row["id"])
        now = datetime.now(UTC)
        slots = open_slots(connection, row, now, test_slot(settings, row, now))
    return {
        "title": row["title"],
        "confirm_phone": bool(row["pending_phone"]),
        "held_slot": booking["starts_at"]
        if booking and booking["starts_at"] > now and row["pending_phone"]
        else None,
        "slots": slots,
        "starts_at": booking and booking["starts_at"],
        "consent_notice": CONSENT_NOTICE,
        "can_reschedule": bool(row["pending_phone"]) or row["reschedule_count"] < 3,
    }


def frozen_voice(connection: Connection, tenant: UUID, screening: UUID) -> Row:
    row = connection.execute(
        """SELECT t.name AS company,c.full_name AS candidate_name,o.title AS role_title,
                  j.description_text,r.extracted_data->'facts'->>'summary' AS resume_summary,
                  j.extracted_data->'facts'->>'summary' AS jd_summary,
                  coalesce(q.duration_minutes,10) * 60 AS duration_seconds
           FROM frontdesk.screenings s
           JOIN frontdesk.tenants t ON t.id=s.tenant_id
           JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
           JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(s.tenant_id,s.opening_id)
           JOIN frontdesk.job_revisions j ON (j.tenant_id,j.id)=(s.tenant_id,s.job_revision_id)
           JOIN frontdesk.resume_revisions r
             ON (r.tenant_id,r.id)=(s.tenant_id,s.resume_revision_id)
           LEFT JOIN frontdesk.question_sets q ON (q.tenant_id,q.id)=(s.tenant_id,s.question_set_id)
           WHERE s.tenant_id=%s AND s.id=%s""",
        (tenant, screening),
    ).fetchone()
    if not row:
        raise invalid_token()
    speech = (
        connection.execute(
            """SELECT provider,model,voice,languages,listening_model,thinking_model
               FROM frontdesk.voice_preferences WHERE tenant_id=%s""",
            (tenant,),
        ).fetchone()
        or DEFAULT_VOICE
    )
    fingerprints = {
        name: sha256(
            (VOICE_PROMPT_DIRECTORY / filename).read_text(encoding="utf-8").encode()
        ).hexdigest()[:16]
        for name, filename in VOICE_PROMPTS.items()
    }
    return {
        "company": row["company"],
        "candidate_name": row["candidate_name"],
        "role_title": row["role_title"],
        "jd_summary": (row["jd_summary"] or row["description_text"])[:VOICE_SUMMARY_LIMIT],
        "resume_summary": (row["resume_summary"] or "Use the approved screening questions.")[
            :VOICE_SUMMARY_LIMIT
        ],
        "company_facts": [],
        "recruiter_instructions": "",
        "voice": speech["voice"],
        "tts_provider": speech["provider"],
        "allowed_languages": speech["languages"],
        "models": {
            **SCORING_MODELS,
            "stt": speech["listening_model"],
            "rp": speech["thinking_model"],
            "tts": speech["model"],
        },
        "grader_reasoning": "high",
        "duration_seconds": row["duration_seconds"],
        "prompt_versions": fingerprints,
        "record_audio": True,
    }


def queue_dial(
    connection: Connection,
    tenant: UUID,
    screening: UUID,
    booking: UUID,
    phone: str,
    start: datetime,
) -> None:
    key = f"initial:{booking}"
    row = connection.execute(
        """INSERT INTO frontdesk.call_attempts (
               tenant_id,screening_id,booking_id,dial_key,attempt_kind,attempt_number,to_phone_e164
           ) VALUES (%s,%s,%s,%s,'initial',1,%s)
           ON CONFLICT (tenant_id,dial_key) DO NOTHING RETURNING id""",
        (tenant, screening, booking, key, phone),
    ).fetchone()
    if row:
        connection.execute(
            """INSERT INTO frontdesk.workflow_jobs (tenant_id,job_type,dedupe_key,payload,run_at)
               VALUES (%s,'dial_attempt',%s,%s,%s) ON CONFLICT (tenant_id,dedupe_key) DO NOTHING""",
            (
                tenant,
                key,
                Jsonb({"attempt_id": str(row["id"]), "screening_id": str(screening)}),
                start,
            ),
        )


def confirm_change(connection: Connection, tenant: UUID, item: Row, phone: str) -> None:
    candidate = item["candidate_id"]
    connection.execute(
        """UPDATE frontdesk.candidates SET pending_phone=NULL,phone_e164=%s,
        phone_confirmed_at=now() WHERE tenant_id=%s AND id=%s""",
        (phone, tenant, candidate),
    )
    connection.execute(
        """UPDATE frontdesk.call_attempts ca SET to_phone_e164=%s,status='queued',phone_hold=false
        FROM frontdesk.screening_bookings b,frontdesk.screenings s
        WHERE ca.tenant_id=%s AND (b.tenant_id,b.id)=(ca.tenant_id,ca.booking_id)
        AND (s.tenant_id,s.id)=(b.tenant_id,b.screening_id) AND s.candidate_id=%s
        AND b.starts_at>now() AND b.status='booked' AND ca.status='cancelled'
        AND ca.phone_hold AND s.status='booked' AND b.consent_withdrawn_at IS NULL
        AND EXISTS (SELECT 1 FROM frontdesk.applications a
          WHERE (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
          AND a.stage='screening' AND a.automation_paused_at IS NULL)""",
        (phone, tenant, candidate),
    )
    connection.execute(
        """UPDATE frontdesk.screenings SET information_answers=
        information_answers || %s WHERE tenant_id=%s AND candidate_id=%s AND status='booked'""",
        (Jsonb({"phone": phone}), tenant, candidate),
    )


def book(database: SharedDatabase, settings: Settings, token: str, payload: BookScreening) -> Row:
    phone = indian_phone(payload.phone)
    start = payload.starts_at
    if not phone or start.tzinfo is None:
        raise AppError(
            "BOOKING_DETAILS", "Choose a slot and enter a valid Indian mobile number.", 422
        )
    with database.transaction() as connection:
        item = resolve(connection, settings, token)
        tenant, screening = item["tenant_id"], item["id"]
        lock(connection, f"phase2-tenant:{tenant}")
        item = resolve(connection, settings, token)
        existing = booking_status(connection, tenant, screening)
        now = datetime.now(UTC)
        original_phone = item["phone_e164"]
        item["phone_e164"] = phone
        if item["pending_phone"] and item["pending_phone"] != phone:
            raise AppError("PHONE_PENDING", "Enter the corrected number from your recruiter.", 409)
        if (
            original_phone
            and phone != original_phone
            and not item["pending_phone"]
            and connection.execute(
                """SELECT 1 FROM frontdesk.screenings s JOIN frontdesk.screening_bookings b
               ON (b.tenant_id,b.screening_id)=(s.tenant_id,s.id)
               WHERE s.tenant_id=%s AND s.candidate_id=%s AND b.status='booked' LIMIT 1""",
                (tenant, item["candidate_id"]),
            ).fetchone()
        ):
            raise AppError("CORRECT_NUMBER", "Ask HR for a phone correction link first.", 409)
        if (
            item["pending_phone"]
            and connection.execute(
                """SELECT 1 FROM frontdesk.screenings s JOIN frontdesk.screening_bookings b
                ON (b.tenant_id,b.screening_id)=(s.tenant_id,s.id)
                JOIN frontdesk.screenings other ON other.tenant_id=s.tenant_id
                JOIN frontdesk.candidates c ON
                  (c.tenant_id,c.id)=(other.tenant_id,other.candidate_id)
                JOIN frontdesk.screening_bookings second
                   ON (second.tenant_id,second.screening_id)=(other.tenant_id,other.id)
                WHERE s.tenant_id=%s AND s.candidate_id=%s AND b.status='booked'
                  AND other.candidate_id<>s.candidate_id AND c.phone_e164=%s AND
                    second.status='booked'
                  AND s.id<>%s AND b.starts_at<second.ends_at+interval '5 minutes'
                  AND second.starts_at<b.ends_at+interval '5 minutes' LIMIT 1""",
                (tenant, item["candidate_id"], phone, screening),
            ).fetchone()
        ):
            raise AppError("PHONE_BUSY", "Another screening uses this number. Contact HR.", 409)
        if require_review(connection, tenant, item["candidate_id"], phone):
            return {"status": "phone_review", "starts_at": None}
        if (
            existing
            and existing["starts_at"] == start
            and not item["pending_phone"]
            and original_phone != phone
        ):
            raise AppError("CONFIRM_NUMBER", "Contact HR to change your booked number.", 409)
        if existing and existing["starts_at"] == start:
            if item["pending_phone"] and start > now:
                if start not in open_slots(connection, item, now, start):
                    raise AppError("SLOT_UNAVAILABLE", "Choose another time for this number.", 409)
                confirm_change(connection, tenant, item, phone)
            elif item["pending_phone"]:
                raise AppError("SLOT_EXPIRED", "Choose a new time.", 409)
            return {"starts_at": start, "status": "booked"}
        extra = test_slot(settings, item, now)
        if start == extra and phone not in {
            indian_phone(number) for number in settings.screening_test_numbers.split(",")
        }:
            raise AppError("TEST_NUMBER_REQUIRED", "Enter the configured test phone number.", 422)
        if start not in open_slots(connection, item, now, extra):
            raise AppError(
                "SLOT_UNAVAILABLE", "That slot is unavailable. Choose another time.", 409
            )
        if (
            existing
            and not item["pending_phone"]
            and (existing["starts_at"] <= now or item["reschedule_count"] >= 3)
        ):
            raise AppError(
                "RESCHEDULE_UNAVAILABLE", "Contact the recruiter to change this call.", 409
            )
        thread = candidate_thread(connection, tenant, screening)
        if not thread:
            raise invalid_token()
        if existing:
            connection.execute(
                """UPDATE frontdesk.screening_bookings SET status='superseded',cancelled_at=now()
                   WHERE tenant_id=%s AND id=%s""",
                (tenant, existing["id"]),
            )
            connection.execute(
                """UPDATE frontdesk.call_attempts SET status='cancelled'
                   WHERE tenant_id=%s AND booking_id=%s AND status='queued'""",
                (tenant, existing["id"]),
            )
        if item["pending_phone"]:
            confirm_change(connection, tenant, item, phone)
        if not thread["frozen_at"]:
            snapshot = frozen_voice(connection, tenant, screening)
            connection.execute(
                """INSERT INTO frontdesk.screening_items (
                       tenant_id,screening_id,position,question_id,prompt_text,category,answer_type,
                       rubric,required,allow_follow_up
                   )
                   SELECT i.tenant_id,%s,i.position,q.id,q.prompt_text,q.category,q.answer_type,
                          q.rubric,i.required,i.allow_follow_up
                   FROM frontdesk.question_set_items i
                   JOIN frontdesk.questions q ON (q.tenant_id,q.id)=(i.tenant_id,i.question_id)
                   WHERE i.tenant_id=%s AND i.question_set_id=%s""",
                (screening, tenant, thread["question_set_id"]),
            )
            connection.execute(
                """UPDATE frontdesk.screenings SET frozen_at=now(),settings_snapshot=%s,
                          question_count=(SELECT count(*) FROM frontdesk.screening_items
                                          WHERE tenant_id=%s AND screening_id=%s)
                   WHERE tenant_id=%s AND id=%s""",
                (Jsonb(snapshot), tenant, screening, tenant, screening),
            )
        booking = uuid4()
        connection.execute(
            """INSERT INTO frontdesk.screening_bookings (
                   tenant_id,id,screening_id,capacity_slot,starts_at,ends_at,
                   consent_notice_version,consent_notice_text,consent_accepted_at
               ) VALUES (%s,%s,%s,1,%s,%s,%s,%s,now())""",
            (
                tenant,
                booking,
                screening,
                start,
                start + SLOT_DURATION,
                CONSENT_VERSION,
                CONSENT_NOTICE,
            ),
        )
        connection.execute(
            """UPDATE frontdesk.candidates SET phone_e164=%s,phone_confirmed_at=now(),
                      email_verified_at=coalesce(email_verified_at,now()),updated_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (phone, tenant, thread["candidate_id"]),
        )
        connection.execute(
            """UPDATE frontdesk.screenings SET status='booked',updated_at=now(),
                      reschedule_count=reschedule_count+%s WHERE tenant_id=%s AND id=%s""",
            (1 if existing else 0, tenant, screening),
        )
        connection.execute(
            """UPDATE frontdesk.applications SET stage='screening',updated_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (tenant, thread["application_id"]),
        )
        extend_retention(connection, tenant, item["candidate_id"])
        connection.execute(
            """INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id)
               VALUES (%s,%s,%s)""",
            (
                tenant,
                "Screening rescheduled" if existing else "Screening booked",
                thread["application_id"],
            ),
        )
        if settings.ats_dial_enabled:
            queue_dial(connection, tenant, screening, booking, phone, start)
        reminder = start - SCREENING_REMINDER_LEAD
        label = start.astimezone(IST).strftime("%d %b at %I:%M %p IST")
        enqueue_message(
            connection,
            tenant,
            thread,
            f"confirmation:{booking}",
            f"Your screening is booked for {label}.",
        )
        if reminder > now:
            enqueue(
                connection,
                tenant,
                "booking_reminder",
                f"reminder:{booking}",
                {
                    "action": "screening_reminder",
                    "screening": str(screening),
                    "booking": str(booking),
                    "label": label,
                },
            )
            connection.execute(
                """UPDATE frontdesk.workflow_jobs SET run_at=%s
                   WHERE tenant_id=%s AND dedupe_key=%s AND status='queued'""",
                (reminder, tenant, f"phase2:reminder:{booking}"),
            )
    return {"starts_at": start, "status": "booked"}


def withdraw(database: SharedDatabase, settings: Settings, token: str) -> Row:
    with database.transaction() as connection:
        item = resolve(connection, settings, token)
        tenant, screening = item["tenant_id"], item["id"]
        lock(connection, f"phase2-tenant:{tenant}")
        item = resolve(connection, settings, token)
        connection.execute(
            """UPDATE frontdesk.screening_bookings SET status='cancelled',cancelled_at=now(),
                      consent_withdrawn_at=CASE WHEN consent_accepted_at IS NOT NULL THEN now() END
               WHERE tenant_id=%s AND screening_id=%s AND status='booked'""",
            (tenant, screening),
        )
        connection.execute(
            """UPDATE frontdesk.call_attempts SET status='cancelled'
               WHERE tenant_id=%s AND screening_id=%s AND status='queued'""",
            (tenant, screening),
        )
        connection.execute(
            """WITH cancelled AS (
                UPDATE frontdesk.screenings SET status='cancelled',updated_at=now()
                WHERE tenant_id=%s AND id=%s AND status<>'cancelled'
                RETURNING tenant_id,application_id)
               INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id)
               SELECT tenant_id,'Candidate cancelled screening',application_id FROM cancelled""",
            (tenant, screening),
        )
    return {"status": "cancelled"}
