from pathlib import Path
from uuid import UUID

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.modules.bulk_intake.models.records import missing

ATTEMPT_ASSET = """
    FROM frontdesk.call_attempts a
    JOIN frontdesk.screening_bookings b ON (b.tenant_id,b.id)=(a.tenant_id,a.booking_id)
    LEFT JOIN frontdesk.assets f ON (f.tenant_id,f.id)=(a.tenant_id,a.recording_asset_id)
         AND f.kind='call_recording' AND f.storage_backend='local' AND f.bucket='voice-recordings'
         AND f.deleted_at IS NULL
         AND (f.retention_expires_at IS NULL OR f.retention_expires_at>now())
         AND b.consent_accepted_at IS NOT NULL AND b.consent_withdrawn_at IS NULL
    JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,
         (SELECT s.candidate_id FROM frontdesk.screenings s
          WHERE (s.tenant_id,s.id)=(a.tenant_id,a.screening_id)))
    WHERE a.tenant_id=%s AND a.screening_id=%s
      AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
"""
PLAYBACK_EVENTS = {
    "screening_flow_tool_called",
    "screening_progress_recorded",
    "screening_call_ended",
}
PLAYBACK_EVENT_FIELDS = {"event", "at", "action", "question_position", "resolution", "outcome"}


def screening_result(database: SharedDatabase, tenant: UUID, screening: UUID) -> Row:
    with database.transaction() as connection:
        summary = connection.execute(
            """SELECT s.id,s.application_id,s.candidate_id,s.opening_id,s.status,s.grading_status,
                      s.overall_score,s.technical_score,s.general_score,s.scored_count,
                      s.question_count,s.handoff_reason,s.finalized_at,o.title,c.full_name,
                      EXISTS (SELECT 1 FROM frontdesk.screening_bookings b
                              WHERE b.tenant_id=s.tenant_id AND b.screening_id=s.id
                                AND b.consent_withdrawn_at IS NOT NULL) AS consent_withdrawn
               FROM frontdesk.screenings s
               JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(s.tenant_id,s.opening_id)
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
               WHERE s.tenant_id=%s AND s.id=%s
                 AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())""",
            (tenant, screening),
        ).fetchone()
        if not summary:
            raise missing()
        attempts = connection.execute(
            f"""SELECT a.id,a.status,a.outcome,a.answered_at,a.ended_at,a.dialed_at,
                       a.attempt_number,a.attempt_kind,
                       f.id IS NOT NULL AS audio_available
                {ATTEMPT_ASSET} ORDER BY a.created_at,a.id""",
            (tenant, screening),
        ).fetchall()
        questions = connection.execute(
            """SELECT i.position,i.prompt_text,i.category,i.answer_status,i.score,i.grade_reason,
                      CASE WHEN EXISTS (SELECT 1 FROM frontdesk.screening_bookings b
                                        WHERE b.tenant_id=i.tenant_id
                                          AND b.screening_id=i.screening_id
                                          AND b.consent_withdrawn_at IS NOT NULL)
                           THEN '[]'::jsonb ELSE i.evidence END AS evidence
               FROM frontdesk.screening_items i WHERE i.tenant_id=%s AND i.screening_id=%s
               ORDER BY i.position""",
            (tenant, screening),
        ).fetchall()
    return {**summary, "attempts": attempts, "questions": questions}


def attempt(connection: Connection, tenant: UUID, screening: UUID, attempt_id: UUID) -> Row:
    row = connection.execute(
        f"""SELECT a.id,a.status,a.answered_at,a.ended_at,a.trace,f.object_key,
                   b.consent_withdrawn_at IS NOT NULL AS consent_withdrawn
            {ATTEMPT_ASSET} AND a.id=%s""",
        (tenant, screening, attempt_id),
    ).fetchone()
    if not row:
        raise missing()
    return row


def playback_events(trace: Row) -> list[Row]:
    """Expose the audio markers without sharing diagnostic logs or provider details."""
    live = trace.get("live", trace)
    if not isinstance(live, dict) or not isinstance(live.get("events"), list):
        return []
    return [
        {key: value for key, value in event.items() if key in PLAYBACK_EVENT_FIELDS}
        for event in live["events"]
        if isinstance(event, dict) and event.get("event") in PLAYBACK_EVENTS
    ]


def transcript(
    database: SharedDatabase,
    tenant: UUID,
    screening: UUID,
    attempt_id: UUID,
    *,
    role: str,
) -> Row:
    with database.transaction() as connection:
        row = attempt(connection, tenant, screening, attempt_id)
        turns = connection.execute(
            """SELECT sequence_no,speaker,turn_text,interrupted,playback_words,
                      CASE WHEN %s::timestamptz IS NOT NULL THEN
                          greatest(0, extract(epoch FROM (spoken_at-%s::timestamptz))*1000)::bigint
                      END
                          AS approximate_start_ms
               FROM frontdesk.call_transcript_turns WHERE tenant_id=%s AND attempt_id=%s
               ORDER BY sequence_no""",
            (row["answered_at"], row["answered_at"], tenant, attempt_id),
        ).fetchall()
        job = connection.execute(
            """SELECT status FROM frontdesk.workflow_jobs
               WHERE tenant_id=%s AND dedupe_key=%s""",
            (tenant, f"phase2:align:{attempt_id}"),
        ).fetchone()
    # A withdrawn consent hides what the call captured, even before the erase has run.
    withdrawn = row["consent_withdrawn"]
    return {
        "id": row["id"],
        "audio_available": row["object_key"] is not None,
        "turns": [] if withdrawn else turns,
        "answered_at": row["answered_at"],
        "ended_at": row["ended_at"],
        "consent_withdrawn": withdrawn,
        "timeline_events": [] if withdrawn else playback_events(row["trace"]),
        **({"trace": row["trace"]} if role == "admin" and not withdrawn else {}),
        "timing_status": job["status"] if job else "unavailable",
    }


def retry_alignment(
    database: SharedDatabase, tenant: UUID, screening: UUID, attempt_id: UUID
) -> Row:
    with database.transaction() as connection:
        lock(connection, f"phase2-tenant:{tenant}")
        recording = attempt(connection, tenant, screening, attempt_id)
        if not recording["object_key"]:
            raise missing()
        job = connection.execute(
            """UPDATE frontdesk.workflow_jobs SET status='queued',attempt_count=0,
                      completed_at=NULL,last_error_code=NULL,run_at=now(),updated_at=now(),
                      payload=payload-'timing_job'-'timing_started'
               WHERE tenant_id=%s AND dedupe_key=%s AND status='failed' RETURNING status""",
            (tenant, f"phase2:align:{attempt_id}"),
        ).fetchone()
    return {"status": job["status"] if job else "unchanged"}


def recording_path(root: Path, attempt_id: UUID, object_key: str | None) -> Path:
    if object_key != f"{attempt_id}.wav":
        raise missing()
    path = (root / object_key).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise missing()
    return path
