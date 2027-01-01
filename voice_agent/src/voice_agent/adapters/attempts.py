"""Queries for outbound attempts and terminal screening state."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from voice_agent.adapters.database import Database
from voice_agent.adapters.jobs import enqueue
from voice_agent.adapters.recordings import RECORDING_MIME, RECORDINGS_BUCKET, RecordingAsset
from voice_agent.core.config import (
    BOOKING_ATTEMPT_LIMIT,
    FIXTURE_TENANT_SLUG,
    MAX_CALL_SECONDS,
    MAX_DIAL_ATTEMPTS,
)
from voice_agent.modules.screening.contracts import Attempt, CloseReason, Outcome, PartialAnswer

TERMINAL_STATUSES = frozenset({"ended", "failed", "cancelled"})
RECONNECT_DELAY = timedelta(seconds=15)
NO_ANSWER_SPACING = timedelta(minutes=5)
RECONNECT_MINIMUM_TIME = timedelta(seconds=30)
# Plivo ends every call at its time limit; a call still open well after that lost its hangup.
STALE_CALL_AGE = timedelta(seconds=MAX_CALL_SECONDS, minutes=5)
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
# The candidate was never interviewed, so the booking ends without a screening.
UNREACHED_OUTCOMES = frozenset({"no_answer", "busy", "voicemail", "callback_requested"})
ATTEMPT_FIELDS = """a.id, a.tenant_id, a.screening_id, a.booking_id, a.to_phone_e164, a.status,
    a.outcome, a.provider_call_id, a.provider_request_id, a.dialed_at, a.answered_at,
    a.ended_at, a.attempt_kind"""


def keeps_no_capture(outcome: Outcome, screening_started: bool) -> bool:
    """A refusal before the screening or a consent withdrawal keeps no audio or transcript."""
    return outcome == "consent_withdrawn" or (outcome == "declined" and not screening_started)


class Attempts:
    """Keep recoverable outbound call state in PostgreSQL."""

    def __init__(
        self,
        db: Database,
        *,
        ats_enabled: bool = False,
        max_dial_attempts: int = MAX_DIAL_ATTEMPTS,
    ) -> None:
        self.db = db
        self.ats_enabled = ats_enabled
        self.max_dial_attempts = max_dial_attempts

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
        """Look up a fixture attempt or an enabled shared ATS workspace attempt."""
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    f"""
                SELECT {ATTEMPT_FIELDS}
                FROM call_attempts AS a JOIN tenants AS t ON t.id = a.tenant_id
                WHERE a.id = %s
                  AND (t.slug = %s OR (%s AND t.slug = 'recruitment-' || t.id::text))
            """,
                    (attempt_id, FIXTURE_TENANT_SLUG, self.ats_enabled),
                )
            ).fetchone()
        return Attempt.model_validate(row) if row else None

    async def stale(self, age: timedelta) -> list[Attempt]:
        """Find calls the carrier should have ended long ago, in case a hangup was lost."""
        async with self.db.transaction() as conn:
            rows = await (
                await conn.execute(
                    f"""
                SELECT {ATTEMPT_FIELDS}
                FROM call_attempts AS a JOIN tenants AS t ON t.id = a.tenant_id
                WHERE a.status IN ('ringing', 'active') AND a.dialed_at < now() - %s
                  AND (t.slug = %s OR (%s AND t.slug = 'recruitment-' || t.id::text))
                ORDER BY a.dialed_at LIMIT 50
            """,
                    (age, FIXTURE_TENANT_SLUG, self.ats_enabled),
                )
            ).fetchall()
        return [Attempt.model_validate(row) for row in rows]

    async def missing_carrier_record(self) -> list[Attempt]:
        """Find calls from the last hour whose carrier record was not ready when they ended."""
        async with self.db.transaction() as conn:
            rows = await (
                await conn.execute(
                    f"""
                SELECT {ATTEMPT_FIELDS}
                FROM call_attempts AS a JOIN tenants AS t ON t.id = a.tenant_id
                WHERE a.status = 'ended' AND a.provider_call_id IS NOT NULL
                  AND a.ended_at BETWEEN now() - interval '1 hour' AND now() - interval '1 minute'
                  AND jsonb_exists(a.trace, 'closure') AND NOT jsonb_exists(a.trace, 'carrier')
                  AND (t.slug = %s OR (%s AND t.slug = 'recruitment-' || t.id::text))
                ORDER BY a.ended_at LIMIT 20
            """,
                    (FIXTURE_TENANT_SLUG, self.ats_enabled),
                )
            ).fetchall()
        return [Attempt.model_validate(row) for row in rows]

    async def live_calls(self) -> int:
        """Count calls holding a carrier channel: dialing, ringing or connected."""
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                SELECT count(*) AS live
                FROM call_attempts AS a JOIN tenants AS t ON t.id = a.tenant_id
                WHERE a.status IN ('dial_unknown', 'ringing', 'active') AND a.dialed_at > now() - %s
                  AND (t.slug = %s OR (%s AND t.slug = 'recruitment-' || t.id::text))
            """,
                    (STALE_CALL_AGE, FIXTURE_TENANT_SLUG, self.ats_enabled),
                )
            ).fetchone()
        return int(row["live"]) if row else 0

    async def resume_deadline(self, attempt: Attempt) -> datetime | None:
        """Return when a call that continues an interrupted one must end, or None for a new one."""
        async with self.db.transaction() as conn:
            left = await self.screening_time_left(conn, attempt)
            if left is None and attempt.attempt_kind != "reconnect":
                return None
            return await self.reconnect_deadline(conn, attempt, datetime.now(UTC), left)

    async def screening_time_left(
        self, conn: AsyncConnection[DictRow], attempt: Attempt
    ) -> timedelta | None:
        """Count only time spent on this booking's calls; None if no screening has started."""
        row = await (
            await conn.execute(
                """SELECT max((trace#>>'{closure,duration_seconds}')::int) * interval '1 second'
                    - sum(ended_at - (trace#>>'{closure,screening_started_at}')::timestamptz)
                    AS time_left
               FROM call_attempts WHERE (tenant_id,booking_id)=(%s,%s) AND ended_at IS NOT NULL
                 AND trace#>>'{closure,screening_started_at}' IS NOT NULL""",
                (attempt.tenant_id, attempt.booking_id),
            )
        ).fetchone()
        return row["time_left"] if row else None

    async def reconnect_deadline(
        self,
        conn: AsyncConnection[DictRow],
        attempt: Attempt,
        starts: datetime,
        time_left: timedelta | None,
    ) -> datetime | None:
        row = await (
            await conn.execute(
                """SELECT least(b.ends_at, %s::timestamptz + %s::interval) AS deadline
               FROM screening_bookings b WHERE (b.tenant_id,b.id)=(%s,%s)""",
                (starts, time_left, attempt.tenant_id, attempt.booking_id),
            )
        ).fetchone()
        return row["deadline"] if row else None

    async def reserve(self, attempt: Attempt) -> bool:
        """Reserve the carrier side effect before making the network request."""
        async with self.db.transaction() as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"phase2-tenant:{attempt.tenant_id}",),
            )
            booking = await (
                await conn.execute(
                    """
                SELECT 1 FROM screening_bookings b
                JOIN screenings s ON (s.tenant_id,s.id)=(b.tenant_id,b.screening_id)
                JOIN candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
                JOIN tenants t ON t.id=b.tenant_id
                JOIN applications app ON (app.tenant_id,app.id)=(s.tenant_id,s.application_id)
                WHERE (b.tenant_id,b.id) = (%s,%s) AND b.status='booked'
                    AND now()>=b.starts_at AND now()<b.ends_at AND consent_accepted_at IS NOT NULL
                    AND consent_withdrawn_at IS NULL AND app.stage='screening'
                      AND app.automation_paused_at IS NULL
                    AND c.phone_e164=%s AND c.email_opt_out_at IS NULL
                    AND (t.slug=%s OR (%s AND t.slug='recruitment-' || t.id::text
                         AND c.phone_confirmed_at IS NOT NULL))
                    FOR UPDATE OF b
            """,
                    (
                        attempt.tenant_id,
                        attempt.booking_id,
                        attempt.to_phone_e164,
                        FIXTURE_TENANT_SLUG,
                        self.ats_enabled,
                    ),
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

    async def release(self, attempt: Attempt) -> None:
        """Requeue a reservation the carrier refused before it could place a call."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE call_attempts SET status = 'queued', dialed_at = NULL
                WHERE (tenant_id, id) = (%s, %s) AND status = 'dial_unknown'
                  AND provider_call_id IS NULL
            """,
                (attempt.tenant_id, attempt.id),
            )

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
        alert: str | None = None,
        recording: RecordingAsset | None = None,
        closure: dict[str, object] | None = None,
        partial: PartialAnswer | None = None,
    ) -> None:
        """Commit one terminal result and its grading job together.

        An alert hands the screening to a recruiter and tells HR why the call did not happen.
        """
        if outcome == "timeout" and not (closure and closure.get("screening_started_at")):
            # Silence or a voicemail greeting before consent is an unanswered call.
            outcome = "no_answer"
        handoff = {
            "wrong_person": "wrong_person",
            "human_requested": "human_requested",
        }.get(outcome)
        if unknown:
            handoff = "delivery_unknown"
        elif alert:
            handoff = "other"
        if closure and closure.get("reason") in {
            CloseReason.OFF_TOPIC_LIMIT.value,
            CloseReason.LANGUAGE_UNAVAILABLE.value,
        }:
            handoff = "other"
        discard = keeps_no_capture(outcome, bool(closure and closure.get("screening_started_at")))
        if discard and recording:
            recording.path.unlink(missing_ok=True)
            recording = None
        if partial:
            closure = {**(closure or {}), "partial_answer": partial.model_dump(mode="json")}
        screening_status = (
            "needs_recruiter"
            if handoff
            else "awaiting_rebooking"
            if outcome in UNREACHED_OUTCOMES or outcome == "disconnected"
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
            if discard:
                await conn.execute(
                    "DELETE FROM call_transcript_turns WHERE (tenant_id, attempt_id) = (%s, %s)",
                    (attempt.tenant_id, attempt.id),
                )
            if alert and self.ats_enabled:
                await conn.execute(
                    """INSERT INTO hr_alerts (tenant_id, label, application_id)
                       SELECT tenant_id, %s, application_id FROM screenings
                       WHERE (tenant_id, id) = (%s, %s)""",
                    (alert, attempt.tenant_id, attempt.screening_id),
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
                    INSERT INTO workflow_jobs (tenant_id,job_type,dedupe_key,payload)
                    SELECT tenant_id,'align_transcript',%s,
                           jsonb_build_object('action','align_transcript','screening',id,
                                              'attempt',%s::uuid,'language',language)
                    FROM screenings WHERE (tenant_id,id)=(%s,%s)
                      AND EXISTS (
                          SELECT FROM information_schema.columns
                          WHERE table_schema='frontdesk' AND table_name='call_transcript_turns'
                            AND column_name='playback_words'
                      )
                    ON CONFLICT (tenant_id,dedupe_key) DO NOTHING
                    """,
                    (
                        f"phase2:align:{attempt.id}",
                        attempt.id,
                        attempt.tenant_id,
                        attempt.screening_id,
                    ),
                )
            if (
                self.ats_enabled
                and not handoff
                and outcome in {"no_answer", "busy", "voicemail", "disconnected"}
                and await self.retry_ats_call(conn, attempt, outcome)
            ):
                return
            interrupted = False
            if (
                self.ats_enabled
                and not handoff
                and outcome in {"disconnected", "failed", "no_answer", "busy", "voicemail"}
            ):
                interrupted = bool(
                    await (
                        await conn.execute(
                            """SELECT 1 FROM call_attempts WHERE tenant_id=%s AND booking_id=%s
                       AND outcome='disconnected' AND answered_at IS NOT NULL LIMIT 1""",
                            (attempt.tenant_id, attempt.booking_id),
                        )
                    ).fetchone()
                )
            if interrupted or (self.ats_enabled and outcome == "disconnected" and not handoff):
                handoff, screening_status = "other", "needs_recruiter"
            if partial:
                await conn.execute(
                    """UPDATE screening_items SET answer_status='needs_review',
                           answer_attempt_id=%s,answered_at=now(),evidence=%s,
                           grade_reason='Call ended before the answer could be confirmed.'
                       WHERE (tenant_id,screening_id,position)=(%s,%s,%s)
                         AND answer_status='unanswered'""",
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
            answered = row["answered_at"] is not None
            if not answered and outcome == "disconnected":
                previous = await (
                    await conn.execute(
                        """SELECT 1 FROM call_attempts WHERE tenant_id=%s AND booking_id=%s
                       AND answered_at IS NOT NULL LIMIT 1""",
                        (attempt.tenant_id, attempt.booking_id),
                    )
                ).fetchone()
                answered = previous is not None
            booking_status = (
                "no_answer"
                if not answered or outcome in UNREACHED_OUTCOMES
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
            # An interrupted screening is graded on what the candidate already answered.
            if interrupted or (
                answered and (outcome in GRADABLE_OUTCOMES or candidate_ended_screening)
            ):
                await enqueue(
                    conn,
                    attempt.tenant_id,
                    "grade_screening",
                    f"grade:{attempt.screening_id}:{attempt.id}",
                    {"screening_id": str(attempt.screening_id)},
                )
            if interrupted or (self.ats_enabled and not handoff and outcome in UNREACHED_OUTCOMES):
                event = "call_interrupted" if interrupted else "call_missed"
                await conn.execute(
                    """INSERT INTO workflow_jobs (tenant_id,job_type,dedupe_key,payload)
                       SELECT t.id,'screening_follow_up',%s,%s FROM tenants t
                       WHERE t.id=%s AND t.slug='recruitment-' || t.id::text
                       ON CONFLICT (tenant_id,dedupe_key) DO NOTHING""",
                    (
                        f"phase2:call-missed:{attempt.booking_id}",
                        Jsonb(
                            {
                                "action": "screening_timer",
                                "screening": str(attempt.screening_id),
                                "kind": f"{event}:{attempt.booking_id}",
                            }
                        ),
                        attempt.tenant_id,
                    ),
                )

    async def retry_ats_call(
        self,
        conn: AsyncConnection[DictRow],
        attempt: Attempt,
        outcome: Outcome,
    ) -> bool:
        reconnect = outcome == "disconnected"
        kind = "reconnect" if reconnect else "no_answer_retry"
        row = await (
            await conn.execute(
                """SELECT b.starts_at,b.ends_at,(SELECT count(*) FROM call_attempts
                       WHERE tenant_id=b.tenant_id AND booking_id=b.id) AS attempts,
                       coalesce((SELECT max(attempt_number)
                       FROM call_attempts WHERE tenant_id=b.tenant_id AND booking_id=b.id
                         AND attempt_kind=%s),0)+1 AS position
               FROM screening_bookings b JOIN tenants t ON t.id=b.tenant_id
               JOIN screenings s ON (s.tenant_id,s.id)=(b.tenant_id,b.screening_id)
               JOIN applications a ON (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
               JOIN candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
               WHERE b.tenant_id=%s AND b.id=%s AND b.status='booked'
                 AND t.slug='recruitment-' || t.id::text AND a.stage='screening'
                 AND c.email_opt_out_at IS NULL AND b.consent_withdrawn_at IS NULL
                 AND b.consent_accepted_at IS NOT NULL
               FOR UPDATE OF b""",
                (kind, attempt.tenant_id, attempt.booking_id),
            )
        ).fetchone()
        limit = BOOKING_ATTEMPT_LIMIT if reconnect else self.max_dial_attempts
        if not row or row["attempts"] >= limit:
            return False
        now = datetime.now(UTC)
        scheduled = (
            now + RECONNECT_DELAY
            if reconnect
            else max(
                now + NO_ANSWER_SPACING, row["starts_at"] + NO_ANSWER_SPACING * row["position"]
            )
        )
        if scheduled >= row["ends_at"]:
            return False
        time_left = await self.screening_time_left(conn, attempt)
        if reconnect or time_left is not None:
            deadline = await self.reconnect_deadline(conn, attempt, scheduled, time_left)
            if deadline is not None and scheduled + RECONNECT_MINIMUM_TIME >= deadline:
                return False
        key = f"{kind}:{attempt.booking_id}:{row['position']}"
        retry = await (
            await conn.execute(
                """INSERT INTO call_attempts (tenant_id,screening_id,booking_id,dial_key,
                       attempt_kind,attempt_number,to_phone_e164)
               VALUES (%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (tenant_id,dial_key) DO NOTHING RETURNING id""",
                (
                    attempt.tenant_id,
                    attempt.screening_id,
                    attempt.booking_id,
                    key,
                    kind,
                    row["position"],
                    attempt.to_phone_e164,
                ),
            )
        ).fetchone()
        if retry:
            await enqueue(
                conn,
                attempt.tenant_id,
                "dial_attempt",
                key,
                {
                    "attempt_id": str(retry["id"]),
                    "screening_id": str(attempt.screening_id),
                },
                delay=scheduled - now,
            )
        return True
