"""Queries for outbound attempts and terminal screening state."""

from datetime import timedelta
from uuid import UUID

from psycopg.types.json import Jsonb

from voice_agent.adapters.database import Database
from voice_agent.adapters.jobs import enqueue
from voice_agent.adapters.recordings import RECORDING_MIME, RECORDINGS_BUCKET, RecordingAsset
from voice_agent.core.config import FIXTURE_TENANT_SLUG
from voice_agent.modules.screening.contracts import Attempt, CloseReason, Outcome, PartialAnswer

TERMINAL_STATUSES = frozenset({"ended", "failed", "cancelled"})
GRADABLE_OUTCOMES = frozenset(
    {
        "completed",
        "disconnected",
        "timeout",
        "busy",
        "human_requested",
        "failed",
    }
)


class Attempts:
    """Keep recoverable outbound call state in PostgreSQL."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def save_trace(self, attempt: Attempt, stage: str, data: dict[str, object]) -> None:
        """Update one trace section without overwriting concurrent trace writers."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE call_attempts SET trace = trace || jsonb_build_object(%s::text, %s::jsonb)
                WHERE (tenant_id, id) = (%s, %s)
                """,
                (stage, Jsonb(data), attempt.tenant_id, attempt.id),
            )

    async def trace(self, attempt_id: UUID) -> dict[str, object] | None:
        """Read the fixture attempt's trace from the local database."""
        async with self.db.transaction() as conn:
            return await (
                await conn.execute(
                    """
                    SELECT a.id AS attempt_id, a.screening_id, a.provider_call_id,
                        a.outcome, a.trace
                    FROM call_attempts a JOIN tenants t ON t.id = a.tenant_id
                    WHERE a.id = %s AND t.slug = %s
                    """,
                    (attempt_id, FIXTURE_TENANT_SLUG),
                )
            ).fetchone()

    async def queue(self, screening_id: UUID, booking_id: UUID) -> UUID:
        """Create exactly one initial attempt and its job for a fixture booking."""
        key = f"initial:{booking_id}"
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                SELECT b.tenant_id, c.phone_e164,
                    b.starts_at <= now() AND now() < b.ends_at
                        AND b.status = 'booked' AND b.consent_accepted_at IS NOT NULL
                        AND b.consent_withdrawn_at IS NULL AND s.frozen_at IS NOT NULL AS eligible
                FROM screening_bookings AS b
                JOIN screenings AS s ON (s.tenant_id, s.id) = (b.tenant_id, b.screening_id)
                JOIN tenants AS t ON t.id = b.tenant_id
                JOIN candidates AS c ON (c.tenant_id, c.id) = (s.tenant_id, s.candidate_id)
                WHERE b.id = %s AND s.id = %s AND t.slug = %s
                FOR UPDATE OF b
            """,
                    (booking_id, screening_id, FIXTURE_TENANT_SLUG),
                )
            ).fetchone()
            if row is None:
                raise ValueError("Fixture screening and booking were not found.")
            tenant_id = UUID(str(row["tenant_id"]))
            existing = await (
                await conn.execute(
                    """
                SELECT id FROM call_attempts WHERE tenant_id = %s AND dial_key = %s
            """,
                    (tenant_id, key),
                )
            ).fetchone()
            if existing:
                return UUID(str(existing["id"]))
            if not row["eligible"] or not row["phone_e164"]:
                raise ValueError("The fixture requires a current booking and accepted consent.")
            inserted = await (
                await conn.execute(
                    """
                INSERT INTO call_attempts (
                    tenant_id, screening_id, booking_id, dial_key, attempt_kind, attempt_number,
                    to_phone_e164
                ) VALUES (%s, %s, %s, %s, 'initial', 1, %s) RETURNING id
            """,
                    (tenant_id, screening_id, booking_id, key, row["phone_e164"]),
                )
            ).fetchone()
            if inserted is None:
                raise RuntimeError("The outbound attempt was not created.")
            attempt_id = UUID(str(inserted["id"]))
            await enqueue(
                conn,
                tenant_id,
                "dial_attempt",
                key,
                {"attempt_id": str(attempt_id), "screening_id": str(screening_id)},
            )
        return attempt_id

    async def get(self, attempt_id: UUID) -> Attempt | None:
        """Look up an attempt scoped to the fixture tenant."""
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                SELECT a.id, a.tenant_id, a.screening_id, a.booking_id, a.to_phone_e164,
                    a.status, a.outcome, a.provider_call_id, a.provider_request_id, a.dialed_at,
                    a.answered_at, a.ended_at
                FROM call_attempts AS a JOIN tenants AS t ON t.id = a.tenant_id
                WHERE a.id = %s AND t.slug = %s
            """,
                    (attempt_id, FIXTURE_TENANT_SLUG),
                )
            ).fetchone()
        return Attempt.model_validate(row) if row else None

    async def reserve(self, attempt: Attempt) -> bool:
        """Reserve the carrier side effect before making the network request."""
        async with self.db.transaction() as conn:
            booking = await (
                await conn.execute(
                    """
                SELECT 1 FROM screening_bookings
                WHERE (tenant_id, id) = (%s, %s) AND status = 'booked'
                    AND now() < ends_at AND consent_accepted_at IS NOT NULL
                    AND consent_withdrawn_at IS NULL FOR UPDATE
            """,
                    (attempt.tenant_id, attempt.booking_id),
                )
            ).fetchone()
            if booking is None:
                return False
            updated = await conn.execute(
                """
                UPDATE call_attempts SET status = 'dial_unknown', dialed_at = now()
                WHERE (tenant_id, id) = (%s, %s) AND status = 'queued'
            """,
                (attempt.tenant_id, attempt.id),
            )
            return updated.rowcount == 1

    async def schedule_reconciliation(self, attempt: Attempt) -> None:
        """Recover a dial that may have reached the carrier before a timeout."""
        async with self.db.transaction() as conn:
            await enqueue(
                conn,
                attempt.tenant_id,
                "reconcile_call",
                f"reconcile:{attempt.id}",
                {"attempt_id": str(attempt.id), "screening_id": str(attempt.screening_id)},
                delay=timedelta(seconds=5),
                max_attempts=6,
            )

    async def note_request(self, attempt: Attempt, request_id: str) -> None:
        """Store the carrier request ID without disturbing an early callback."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE call_attempts SET provider_request_id = %s
                WHERE (tenant_id, id) = (%s, %s)
            """,
                (request_id, attempt.tenant_id, attempt.id),
            )

    async def bind(self, attempt: Attempt, call_id: str, *, answered: bool) -> bool:
        """Bind a provider call to one reserved attempt without reviving a closed call."""
        async with self.db.transaction() as conn:
            updated = await conn.execute(
                """
                UPDATE call_attempts SET provider_call_id = %s,
                    status = CASE WHEN %s OR status = 'active' THEN 'active' ELSE 'ringing' END,
                    answered_at = CASE WHEN %s THEN COALESCE(answered_at, now())
                        ELSE answered_at END
                WHERE (tenant_id, id) = (%s, %s) AND status IN (
                    'dial_unknown', 'ringing', 'active'
                ) AND (provider_call_id IS NULL OR provider_call_id = %s)
            """,
                (call_id, answered, answered, attempt.tenant_id, attempt.id, call_id),
            )
            if updated.rowcount != 1:
                return False
            if answered:
                await conn.execute(
                    """
                    UPDATE screenings SET status = 'in_progress', updated_at = now()
                    WHERE (tenant_id, id) = (%s, %s) AND status = 'booked'
                """,
                    (attempt.tenant_id, attempt.screening_id),
                )
            return True

    async def finish(
        self,
        attempt: Attempt,
        outcome: Outcome,
        *,
        unknown: bool = False,
        recording: RecordingAsset | None = None,
        closure: dict[str, object] | None = None,
        partial: PartialAnswer | None = None,
    ) -> None:
        """Commit one terminal result and its grading job together."""
        handoff = {
            "wrong_person": "wrong_person",
            "human_requested": "human_requested",
        }.get(outcome)
        if unknown:
            handoff = "delivery_unknown"
        screening_status = (
            "needs_recruiter"
            if handoff
            else "awaiting_rebooking"
            if outcome in {"busy", "no_answer", "voicemail", "disconnected"}
            else "declined"
            if outcome in {"declined", "consent_withdrawn"}
            else "cancelled"
            if outcome == "failed"
            else "completed"
        )
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                    UPDATE call_attempts SET status = 'ended', outcome = %s, ended_at = now(),
                        trace = trace || %s::jsonb
                WHERE (tenant_id, id) = (%s, %s)
                    AND status NOT IN ('ended','failed','cancelled')
                RETURNING answered_at
            """,
                    (
                        outcome,
                        Jsonb({"closure": closure} if closure else {}),
                        attempt.tenant_id,
                        attempt.id,
                    ),
                )
            ).fetchone()
            if row is None:
                return
            if partial:
                await conn.execute(
                    """
                    UPDATE screening_items SET answer_status = 'needs_review',
                        answer_attempt_id = %s, answered_at = now(), evidence = %s,
                        grade_reason = 'Call ended before the answer could be confirmed.'
                    WHERE (tenant_id, screening_id, position) = (%s, %s, %s)
                        AND answer_status = 'unanswered'
                    """,
                    (
                        attempt.id,
                        Jsonb(
                            [
                                {"attempt_id": str(attempt.id), "sequence_no": sequence}
                                for sequence in partial.evidence_turns
                            ]
                        ),
                        attempt.tenant_id,
                        attempt.screening_id,
                        partial.position,
                    ),
                )
            if recording:
                await conn.execute(
                    """
                    WITH new_asset AS (
                        INSERT INTO assets (
                            tenant_id, kind, storage_backend, bucket, object_key,
                            mime_type, byte_length, sha256
                        ) VALUES (%s, 'call_recording', 'local', %s, %s, %s, %s, %s)
                        RETURNING id
                    )
                    UPDATE call_attempts SET recording_asset_id = new_asset.id FROM new_asset
                    WHERE (tenant_id, call_attempts.id) = (%s, %s)
                """,
                    (
                        attempt.tenant_id,
                        RECORDINGS_BUCKET,
                        recording.path.name,
                        RECORDING_MIME,
                        recording.byte_length,
                        recording.sha256,
                        attempt.tenant_id,
                        attempt.id,
                    ),
                )
            await conn.execute(
                """
                UPDATE screenings SET status = %s, handoff_reason = %s,
                    handoff_status = %s, finalized_at = now(), updated_at = now()
                WHERE (tenant_id, id) = (%s, %s) AND finalized_at IS NULL
            """,
                (
                    screening_status,
                    handoff,
                    "open" if handoff else None,
                    attempt.tenant_id,
                    attempt.screening_id,
                ),
            )
            booking_status = (
                "no_answer"
                if not row["answered_at"]
                else "cancelled"
                if outcome == "consent_withdrawn"
                else "completed"
            )
            await conn.execute(
                """
                UPDATE screening_bookings SET status = %s,
                    consent_withdrawn_at = CASE WHEN %s THEN now() ELSE consent_withdrawn_at END
                WHERE (tenant_id, id) = (%s, %s) AND status = 'booked'
            """,
                (
                    booking_status,
                    outcome == "consent_withdrawn",
                    attempt.tenant_id,
                    attempt.booking_id,
                ),
            )
            candidate_ended_screening = (
                outcome == "declined"
                and closure is not None
                and closure.get("reason") == CloseReason.CANDIDATE_ENDED.value
                and bool(closure.get("screening_started_at"))
            )
            if row["answered_at"] and (outcome in GRADABLE_OUTCOMES or candidate_ended_screening):
                await enqueue(
                    conn,
                    attempt.tenant_id,
                    "grade_screening",
                    f"grade:{attempt.screening_id}",
                    {"screening_id": str(attempt.screening_id)},
                )
