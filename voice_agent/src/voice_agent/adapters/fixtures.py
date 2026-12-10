"""Seed a fictional, already-booked interview in the reviewed Frontdesk schema."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from voice_agent.adapters.database import Database
from voice_agent.adapters.provider_models import STAGES
from voice_agent.adapters.voice_settings import VoiceModels
from voice_agent.core.config import (
    FIXTURE_TENANT_SLUG,
)
from voice_agent.modules.screening.contracts import FrozenConfig, ScreeningFixture
from voice_agent.prompts.loader import versions

NOTICE = "Standalone AI screening test. A transcript and answers are kept for evaluation."
RECORDING_NOTICE = (
    "Standalone AI screening test. Local call audio, a transcript and answers "
    "are kept for evaluation."
)


async def insertion(
    conn: AsyncConnection[DictRow],
    statement: str,
    args: tuple[object, ...],
) -> UUID:
    """Resolve the ID returned by one fixture insert."""
    row = await (await conn.execute(statement, args)).fetchone()
    if row is None or not isinstance(row["id"], UUID):
        raise RuntimeError("The fixture insert did not return an ID.")
    return row["id"]


async def seed(
    db: Database,
    fixture: ScreeningFixture,
    destination: str,
    voice: str,
    acknowledgement_version: str | None,
    *,
    accepted: bool,
    record_audio: bool = False,
    models: VoiceModels | None = None,
) -> tuple[UUID, UUID]:
    """Create one isolated fixture screening, retaining no customer data."""
    fixture.validate_order()
    suffix = uuid4().hex
    email = f"voice-{suffix}@example.test"
    selected = models or VoiceModels(voice=voice)
    snapshot = FrozenConfig.model_validate(
        {
            **fixture.model_dump(exclude={"language", "questions"}),
            "voice": voice,
            "tts_provider": selected.tts_provider,
            "stt_provider": selected.stt_provider,
            "rp_provider": selected.rp_provider,
            "frp_provider": selected.frp_provider,
            "grader_provider": selected.grader_provider,
            "rp_reasoning": selected.rp_reasoning,
            "frp_reasoning": selected.frp_reasoning,
            "grader_reasoning": selected.grader_reasoning,
            "tts_pace": selected.pace,
            "prompt_versions": versions(),
            "models": {stage: getattr(selected, stage) for stage in STAGES},
            "acknowledgement_version": acknowledgement_version,
            "record_audio": record_audio,
        }
    )
    now = datetime.now(UTC)
    async with db.transaction() as conn:
        tenant = await insertion(
            conn,
            """
            INSERT INTO tenants (name, slug) VALUES (%s, %s)
            ON CONFLICT (slug) DO UPDATE SET slug = excluded.slug RETURNING id
        """,
            (fixture.company, FIXTURE_TENANT_SLUG),
        )
        user = await insertion(
            conn,
            "INSERT INTO users (email, name) VALUES (%s, 'Fixture recruiter') RETURNING id",
            (f"staff-{suffix}@example.test",),
        )
        member = await insertion(
            conn,
            """
            INSERT INTO tenant_members (tenant_id, user_id, role) VALUES (%s, %s, 'admin')
            RETURNING id
        """,
            (tenant, user),
        )
        mailbox = await insertion(
            conn,
            """
            INSERT INTO mailbox_connections
                (tenant_id, connected_by_member_id, provider, mailbox_address, composio_user_id)
            VALUES (%s, %s, 'gmail', %s, 'voice-fixture') RETURNING id
        """,
            (tenant, member, f"mail-{suffix}@example.test"),
        )
        candidate = await insertion(
            conn,
            """
            INSERT INTO candidates
                (tenant_id, email, full_name, phone_e164, email_verified_at, phone_confirmed_at)
            VALUES (%s, %s, %s, %s, now(), now()) RETURNING id
        """,
            (tenant, email, fixture.candidate_name, destination),
        )
        thread = await insertion(
            conn,
            """
            INSERT INTO email_threads
                (tenant_id, mailbox_id, candidate_id, provider_thread_id, intake_status)
            VALUES (%s, %s, %s, %s, 'matched') RETURNING id
        """,
            (tenant, mailbox, candidate, suffix),
        )
        message = await insertion(
            conn,
            """
            INSERT INTO email_messages (
                tenant_id, thread_id, mailbox_id, direction, kind, provider_message_id,
                from_address, to_address, subject, body_text, delivery_status, received_at
            ) VALUES (%s, %s, %s, 'inbound', 'resume', %s, %s, %s,
                'Fictional CV', %s, 'received', now()) RETURNING id
        """,
            (tenant, thread, mailbox, suffix, email, "test@example.test", fixture.resume_summary),
        )
        resume = await insertion(
            conn,
            """
            INSERT INTO resume_revisions (
                tenant_id, candidate_id, source_message_id, revision, extraction_status,
                extracted_data, extracted_at
            ) VALUES (%s, %s, %s, 1, 'ready', %s, now()) RETURNING id
        """,
            (tenant, candidate, message, Jsonb({"summary": fixture.resume_summary})),
        )
        opening = await insertion(
            conn,
            """
            INSERT INTO job_openings (tenant_id, owner_member_id, title, status)
            VALUES (%s, %s, %s, 'open') RETURNING id
        """,
            (tenant, member, fixture.role_title),
        )
        revision = await insertion(
            conn,
            """
            INSERT INTO job_revisions
                (tenant_id, opening_id, authored_by_member_id, revision, description_text,
                 published_at, extracted_data)
            VALUES (%s, %s, %s, 1, %s, now(), %s) RETURNING id
        """,
            (tenant, opening, member, fixture.jd_summary, Jsonb({"summary": fixture.jd_summary})),
        )
        application = await insertion(
            conn,
            """
            INSERT INTO applications
                (tenant_id, candidate_id, opening_id, resume_revision_id, job_revision_id, stage)
            VALUES (%s, %s, %s, %s, %s, 'screening') RETURNING id
        """,
            (tenant, candidate, opening, resume, revision),
        )
        screening = await insertion(
            conn,
            """
            INSERT INTO screenings (
                tenant_id, application_id, candidate_id, opening_id, job_revision_id,
                resume_revision_id, email_thread_id, status, language, settings_snapshot
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'booked', %s, %s) RETURNING id
        """,
            (
                tenant,
                application,
                candidate,
                opening,
                revision,
                resume,
                thread,
                fixture.language,
                Jsonb(snapshot.model_dump(mode="json")),
            ),
        )
        for question in fixture.questions:
            await conn.execute(
                """
                INSERT INTO screening_items (
                    tenant_id, screening_id, position, prompt_text, category, answer_type,
                    rubric, required, allow_follow_up
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
                (
                    tenant,
                    screening,
                    question.position,
                    question.prompt_text,
                    question.category,
                    question.answer_type,
                    Jsonb(
                        {
                            "criteria": [item.model_dump(mode="json") for item in question.rubric],
                        }
                    ),
                    question.required,
                    question.allow_follow_up,
                ),
            )
        await conn.execute(
            "UPDATE screenings SET frozen_at = now() WHERE (tenant_id, id) = (%s, %s)",
            (tenant, screening),
        )
        booking = await insertion(
            conn,
            """
            INSERT INTO screening_bookings (
                tenant_id, screening_id, capacity_slot, starts_at, ends_at,
                consent_notice_version, consent_notice_text, consent_accepted_at
            ) SELECT %s, %s, COALESCE(max(capacity_slot), 0) + 1, %s, %s, %s,
                %s, %s FROM screening_bookings WHERE tenant_id = %s AND status = 'booked'
            RETURNING id
        """,
            (
                tenant,
                screening,
                now,
                now + timedelta(seconds=fixture.duration_seconds),
                "test-recording-v1" if record_audio else "test-transcript-v1",
                RECORDING_NOTICE if record_audio else NOTICE,
                now if accepted else None,
                tenant,
            ),
        )
    return screening, booking
