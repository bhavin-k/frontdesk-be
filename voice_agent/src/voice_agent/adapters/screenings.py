"""Persistence for frozen inputs, answers, transcripts and grading."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from psycopg.types.json import Jsonb

from voice_agent.adapters.database import Database
from voice_agent.adapters.recordings import RECORDINGS_BUCKET, RECORDINGS_DIR
from voice_agent.core.config import FIXTURE_TENANT_SLUG
from voice_agent.modules.screening.closing import close_reason_text
from voice_agent.modules.screening.contracts import (
    AnswerEvidence,
    AnswerStatus,
    AnswerValue,
    Attempt,
    ConfirmedAnswer,
    FrozenScreening,
    Job,
    Question,
    QuestionProgress,
    ResolvedQuestion,
    TranscriptTurn,
)
from voice_agent.modules.screening.scoring import calculate_scores


@dataclass(frozen=True, slots=True)
class QuestionGrade:
    """Validated output ready for persistence."""

    position: int
    category: str
    score: Decimal | None
    reason: str
    evidence: list[dict[str, str | int]]
    awards: list[dict[str, str | int]]
    source_attempt_id: UUID
    status: AnswerStatus = "answered"
    answer_value: AnswerValue | None = None
    answer_date: date | None = None
    answered_at: datetime | None = None
    validation_failed: bool = False


QUESTION_FIELDS = (
    "position",
    "prompt_text",
    "category",
    "answer_type",
    "rubric",
    "required",
    "allow_follow_up",
)
MAX_REVIEW_UTTERANCE_CHARACTERS = 1200


def read_question(row: dict[str, object]) -> Question:
    """Translate a frozen database row into the domain contract."""
    fields = {name: row[name] for name in QUESTION_FIELDS}
    rubric = fields["rubric"]
    if not isinstance(rubric, dict):
        raise ValueError("Invalid frozen rubric.")
    fields["rubric"] = rubric.get("criteria")
    return Question.model_validate(fields)


class Screenings:
    """Read and update screening records through short transactions."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def snapshot(
        self, tenant_id: UUID, screening_id: UUID, booking_id: UUID | None = None
    ) -> FrozenScreening:
        """Read the pinned config and questions, with progress from one booking's earlier calls.

        An automatic callback stays in its booking and continues. A slot HR offers again is a new
        booking, so that call starts from the first question.
        """
        async with self.db.transaction() as conn:
            record = await (
                await conn.execute(
                    """
                SELECT settings_snapshot, language FROM screenings
                WHERE (tenant_id, id) = (%s, %s) AND frozen_at IS NOT NULL
            """,
                    (tenant_id, screening_id),
                )
            ).fetchone()
            rows = await (
                await conn.execute(
                    """
                SELECT position, prompt_text, category, answer_type, rubric, required,
                    allow_follow_up FROM screening_items
                WHERE (tenant_id, screening_id) = (%s, %s) ORDER BY position
            """,
                    (tenant_id, screening_id),
                )
            ).fetchall()
            prior = await (
                await conn.execute(
                    """SELECT booking_id,trace->'progress' AS progress FROM call_attempts
                   WHERE (tenant_id,screening_id)=(%s,%s) AND ended_at IS NOT NULL
                   ORDER BY ended_at,id""",
                    (tenant_id, screening_id),
                )
            ).fetchall()
        if not record or not rows:
            raise ValueError("The screening fixture has no frozen questions.")
        progress = {}
        for attempt in prior:
            if attempt["booking_id"] != booking_id:
                continue
            for value in (attempt["progress"] or {}).values():
                item = QuestionProgress.model_validate(value)
                progress[item.position] = item
        return FrozenScreening.model_validate(
            {
                "config": record["settings_snapshot"],
                "language": record["language"],
                "questions": [read_question(row) for row in rows],
                "resolved_positions": set(progress),
                "restarted": any(
                    attempt["booking_id"] != booking_id and attempt["progress"] for attempt in prior
                ),
                "confirmed_positions": {
                    position for position, item in progress.items() if item.status == "answered"
                },
            }
        )

    async def next_sequence(self, attempt: Attempt) -> int:
        """Continue sequence numbering after a media restart."""
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                SELECT COALESCE(max(sequence_no), 0) + 1 AS next_sequence FROM call_transcript_turns
                WHERE (tenant_id, attempt_id) = (%s, %s)
            """,
                    (attempt.tenant_id, attempt.id),
                )
            ).fetchone()
        return int(row["next_sequence"]) if row else 1

    async def transcript(self, attempt: Attempt, turn: TranscriptTurn) -> None:
        """Persist each final utterance separately from temporary model context."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO call_transcript_turns (
                    tenant_id, attempt_id, sequence_no, speaker, spoken_at, turn_text, interrupted
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, attempt_id, sequence_no) DO NOTHING
            """,
                (
                    attempt.tenant_id,
                    attempt.id,
                    turn.sequence_no,
                    turn.speaker,
                    turn.spoken_at,
                    turn.turn_text,
                    turn.interrupted,
                ),
            )

    async def transcript_since(
        self, attempt: Attempt, since: datetime, *, limit: int
    ) -> list[TranscriptTurn]:
        """Read saved turns for this call after the candidate gave consent."""
        async with self.db.transaction() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT sequence_no, speaker, spoken_at, turn_text, interrupted
                    FROM call_transcript_turns
                    WHERE (tenant_id, attempt_id) = (%s, %s) AND spoken_at >= %s
                    ORDER BY sequence_no LIMIT %s
                    """,
                    (attempt.tenant_id, attempt.id, since, limit),
                )
            ).fetchall()
        return [TranscriptTurn.model_validate(row) for row in rows]

    async def save_progress(
        self, attempt: Attempt, progress: QuestionProgress, *, previous: QuestionProgress | None
    ) -> bool:
        """Save a new resolution or replace the exact earlier state of a revisited question."""
        position = str(progress.position)
        async with self.db.transaction() as conn:
            result = await conn.execute(
                """
                UPDATE call_attempts SET trace = jsonb_set(
                    trace, '{progress}', coalesce(trace -> 'progress', '{}'::jsonb)
                        || jsonb_build_object(%s::text, %s::jsonb)
                )
                WHERE (tenant_id, id) = (%s, %s) AND status = 'active'
                    AND (trace -> 'progress' -> %s::text) IS NOT DISTINCT FROM %s::jsonb
            """,
                (
                    position,
                    Jsonb(progress.model_dump(mode="json")),
                    attempt.tenant_id,
                    attempt.id,
                    position,
                    Jsonb(previous.model_dump(mode="json")) if previous else None,
                ),
            )
            return result.rowcount == 1

    async def saved_progress(self, attempt: Attempt) -> list[QuestionProgress]:
        """Recover question status and evidence when the same attempt is reopened."""
        async with self.db.transaction() as conn:
            row = await (
                await conn.execute(
                    """
                    SELECT trace -> 'progress' AS progress FROM call_attempts
                    WHERE (tenant_id, id) = (%s, %s)
                    """,
                    (attempt.tenant_id, attempt.id),
                )
            ).fetchone()
        saved = (row["progress"] or {}).values() if row else ()
        return [QuestionProgress.model_validate(value) for value in saved]

    async def answer_turns(self, attempt: Attempt, sequences: list[int]) -> list[AnswerEvidence]:
        """Read only the requested candidate turns from the current tenant and attempt."""
        if not sequences:
            return []
        async with self.db.transaction() as conn:
            rows = await (
                await conn.execute(
                    """
                SELECT sequence_no AS turn, left(turn_text, %s) AS text
                FROM call_transcript_turns
                WHERE (tenant_id, attempt_id) = (%s, %s)
                  AND sequence_no = ANY(%s) AND speaker = 'candidate'
                ORDER BY sequence_no
            """,
                    (MAX_REVIEW_UTTERANCE_CHARACTERS, attempt.tenant_id, attempt.id, sequences),
                )
            ).fetchall()
        return [AnswerEvidence.model_validate(row) for row in rows]

    async def evidence(
        self,
        tenant_id: UUID,
        screening_id: UUID,
    ) -> tuple[
        list[ConfirmedAnswer],
        dict[UUID, list[TranscriptTurn]],
        list[ResolvedQuestion],
        dict[UUID, datetime],
    ]:
        """Read confirmed and interrupted answers with their recorded evidence."""
        async with self.db.transaction() as conn:
            rows = await (
                await conn.execute(
                    """
                SELECT item.position, item.prompt_text, item.category, item.answer_type,
                    item.rubric, item.required, item.allow_follow_up, item.answer_value,
                    item.answer_status, item.evidence,
                    item.answer_attempt_id, (
                        SELECT turn.sequence_no FROM call_transcript_turns AS turn
                        WHERE (turn.tenant_id, turn.attempt_id)
                            = (item.tenant_id, item.answer_attempt_id)
                            AND turn.speaker = 'candidate' AND turn.spoken_at <= item.answered_at
                        ORDER BY turn.sequence_no DESC LIMIT 1
                    ) AS evidence_turn
                FROM screening_items AS item
                WHERE (item.tenant_id, item.screening_id) = (%s, %s)
                ORDER BY item.position
            """,
                    (tenant_id, screening_id),
                )
            ).fetchall()
            progress_rows = await (
                await conn.execute(
                    """
                    SELECT id, answered_at, trace -> 'progress' AS progress,
                        trace #> '{closure,late_evidence}' AS late_evidence,
                        trace #> '{closure,partial_answer}' AS partial_answer
                    FROM call_attempts
                    WHERE (tenant_id, screening_id) = (%s, %s) AND ended_at IS NOT NULL
                    ORDER BY ended_at DESC, id DESC
                    """,
                    (tenant_id, screening_id),
                )
            ).fetchall()
            turns = await (
                await conn.execute(
                    """
                SELECT turn.attempt_id, turn.sequence_no, turn.speaker, turn.spoken_at,
                    turn.turn_text, turn.interrupted
                FROM call_transcript_turns AS turn JOIN call_attempts AS attempt
                    ON (attempt.tenant_id, attempt.id) = (turn.tenant_id, turn.attempt_id)
                WHERE (attempt.tenant_id, attempt.screening_id) = (%s, %s)
                ORDER BY turn.attempt_id, turn.sequence_no
            """,
                    (tenant_id, screening_id),
                )
            ).fetchall()
        answers = [
            ConfirmedAnswer.model_validate(
                {
                    "question": read_question(row),
                    "value": row["answer_value"],
                    "attempt_id": row["answer_attempt_id"],
                    "evidence_turn": row["evidence_turn"],
                    "evidence_turns": [
                        ref["sequence_no"]
                        for ref in row["evidence"]
                        if ref["attempt_id"] == str(row["answer_attempt_id"])
                    ],
                }
            )
            for row in rows
            if (
                row["answer_status"] == "confirmed"
                or (row["answer_status"] == "needs_review" and row["evidence"])
            )
        ]
        # After HR restarts a graded screening, a later call's answer replaces the graded one.
        newest: dict[int, UUID] = {}
        for row in progress_rows:
            for item in map(QuestionProgress.model_validate, (row["progress"] or {}).values()):
                if item.status in {"answered", "insufficient"}:
                    newest.setdefault(item.position, row["id"])
        answers = [
            answer
            for answer in answers
            if newest.get(answer.question.position, answer.attempt_id) == answer.attempt_id
        ]
        graded = {answer.question.position for answer in answers}
        pending = {
            row["position"]: read_question(row)
            for row in rows
            if row["position"] not in graded
            and (row["answer_status"] == "unanswered" or row["position"] in newest)
        }
        resolved: list[ResolvedQuestion] = []
        for row in progress_rows:
            late = row["late_evidence"] or {}
            for position, progress in (row["progress"] or {}).items():
                decision = QuestionProgress.model_validate(
                    {
                        **progress,
                        "evidence_turns": [
                            *progress.get("evidence_turns", []),
                            *late.get(position, []),
                        ],
                    }
                )
                if newest.get(decision.position, row["id"]) != row["id"]:
                    continue
                if question := pending.pop(decision.position, None):
                    resolved.append(
                        ResolvedQuestion(
                            **decision.model_dump(), question=question, attempt_id=row["id"]
                        )
                    )
        for row in progress_rows:
            if (partial := row["partial_answer"]) and (
                question := pending.pop(partial["position"], None)
            ):
                resolved.append(
                    ResolvedQuestion(
                        position=question.position,
                        question=question,
                        attempt_id=row["id"],
                        status="insufficient",
                        evidence_turns=partial["evidence_turns"],
                    )
                )
        by_attempt: dict[UUID, list[TranscriptTurn]] = {}
        for turn in turns:
            attempt_id = UUID(str(turn.pop("attempt_id")))
            by_attempt.setdefault(attempt_id, []).append(TranscriptTurn.model_validate(turn))
        call_times = {row["id"]: row["answered_at"] for row in progress_rows if row["answered_at"]}
        return answers, by_attempt, resolved, call_times

    async def publish_grades(
        self,
        job: Job,
        screening_id: UUID,
        grades: list[QuestionGrade],
        aggregates: tuple[Decimal | None, Decimal | None, Decimal | None],
        model: str,
        prompt_version: str,
        trace: dict[str, object] | None = None,
    ) -> None:
        """Commit evidence, grades and aggregate scores under the current job lease."""
        async with self.db.transaction() as conn:
            leased = await (
                await conn.execute(
                    """
                SELECT 1 FROM workflow_jobs WHERE (tenant_id, id, lease_token) = (%s, %s, %s)
                  AND status = 'leased' AND leased_until > now() FOR UPDATE
            """,
                    (job.tenant_id, job.id, job.lease_token),
                )
            ).fetchone()
            if not leased:
                return
            row = await (
                await conn.execute(
                    """
                SELECT grading_status FROM screenings WHERE (tenant_id, id) = (%s, %s)
                    AND finalized_at IS NOT NULL FOR UPDATE
            """,
                    (job.tenant_id, screening_id),
                )
            ).fetchone()
            if not row or row["grading_status"] == "ready":
                return
            for grade in grades:
                await conn.execute(
                    """
                    UPDATE screening_items SET answer_status = %s, answer_value = %s,
                        answer_attempt_id = %s, answered_at = %s,
                        score = %s, grade_reason = %s, evidence = %s, grade_awards = %s
                    WHERE (tenant_id, screening_id, position) = (%s, %s, %s)
                """,
                    (
                        "confirmed" if grade.score is not None else "needs_review",
                        Jsonb(grade.answer_value) if grade.answer_value is not None else None,
                        grade.source_attempt_id,
                        grade.answered_at,
                        grade.score,
                        grade.reason,
                        Jsonb(grade.evidence),
                        Jsonb(grade.awards),
                        job.tenant_id,
                        screening_id,
                        grade.position,
                    ),
                )
            if trace is not None:
                await conn.execute(
                    """
                    UPDATE call_attempts
                    SET trace = trace || jsonb_build_object('grading', %s::jsonb)
                    WHERE (tenant_id, id) = (
                        SELECT tenant_id, id FROM call_attempts
                        WHERE (tenant_id, screening_id) = (%s, %s) AND ended_at IS NOT NULL
                        ORDER BY ended_at DESC, id LIMIT 1
                    )
                    """,
                    (Jsonb(trace), job.tenant_id, screening_id),
                )
            # Answers the grader could not assess hold the screening for HR review.
            await conn.execute(
                """
                UPDATE screenings SET grading_status = %s,
                    grading_revision = grading_revision + 1,
                    grading_model = %s, grading_prompt_version = %s,
                    overall_score = %s, technical_score = %s, general_score = %s,
                    scored_count = %s, graded_at = now(), updated_at = now()
                WHERE (tenant_id, id) = (%s, %s)
            """,
                (
                    "needs_review"
                    if any(grade.status == "needs_review" for grade in grades)
                    else "ready",
                    model,
                    prompt_version,
                    *aggregates,
                    sum(grade.score is not None for grade in grades),
                    job.tenant_id,
                    screening_id,
                ),
            )

    async def grading_failed(self, job: Job, screening_id: UUID) -> None:
        """Expose a failed grading job in the completed screening result."""
        async with self.db.transaction() as conn:
            await conn.execute(
                """
                UPDATE screenings s SET grading_status = 'failed', updated_at = now()
                WHERE (s.tenant_id, s.id) = (%s, %s)
                    AND s.grading_status NOT IN ('ready', 'needs_review')
                    AND EXISTS (
                        SELECT 1 FROM workflow_jobs j WHERE (j.tenant_id, j.id, j.lease_token)
                            = (%s, %s, %s) AND j.status = 'leased'
                    )
            """,
                (job.tenant_id, screening_id, job.tenant_id, job.id, job.lease_token),
            )

    async def result(self, screening_id: UUID) -> dict[str, object]:
        """Read a compact CLI result for the fixture screening."""
        async with self.db.transaction() as conn:
            summary = await (
                await conn.execute(
                    """
                SELECT s.id, s.status, s.finalized_at, s.grading_status, s.overall_score,
                    s.technical_score, s.general_score, s.scored_count, s.question_count,
                    s.handoff_reason, s.handoff_status,
                    s.settings_snapshot -> 'models' AS models,
                    s.settings_snapshot -> 'tts_provider' AS tts_provider,
                    s.settings_snapshot -> 'stt_provider' AS stt_provider,
                    s.settings_snapshot -> 'rp_provider' AS rp_provider,
                    s.settings_snapshot -> 'frp_provider' AS frp_provider,
                    s.settings_snapshot -> 'grader_provider' AS grader_provider,
                    s.settings_snapshot -> 'rp_reasoning' AS rp_reasoning,
                    s.settings_snapshot -> 'frp_reasoning' AS frp_reasoning,
                    s.settings_snapshot -> 'grader_reasoning' AS grader_reasoning,
                    s.settings_snapshot -> 'tts_pace' AS tts_pace,
                    s.settings_snapshot -> 'joining_policy' AS joining_policy,
                    s.settings_snapshot -> 'duration_seconds' AS duration_seconds
                FROM screenings s JOIN tenants t ON t.id = s.tenant_id
                WHERE s.id = %s AND t.slug = %s
            """,
                    (screening_id, FIXTURE_TENANT_SLUG),
                )
            ).fetchone()
            if not summary:
                raise ValueError("The fixture screening was not found.")
            params = (screening_id, FIXTURE_TENANT_SLUG)
            answers = await (
                await conn.execute(
                    """
                SELECT i.position, i.prompt_text, i.category, i.answer_status, i.answer_value,
                    i.score, i.grade_reason, i.evidence, i.grade_awards
                FROM screening_items i JOIN tenants t ON t.id = i.tenant_id
                WHERE i.screening_id = %s AND t.slug = %s ORDER BY i.position
            """,
                    params,
                )
            ).fetchall()
            attempts = await (
                await conn.execute(
                    """
                SELECT a.id, a.provider_call_id, a.provider_request_id, a.status, a.outcome,
                    a.dialed_at, a.answered_at, a.ended_at, a.trace, asset.object_key AS recording
                FROM call_attempts a JOIN tenants t ON t.id = a.tenant_id
                LEFT JOIN assets asset ON (asset.tenant_id, asset.id) =
                    (a.tenant_id, a.recording_asset_id)
                    AND asset.storage_backend = 'local' AND asset.bucket = %s
                    AND asset.deleted_at IS NULL
                WHERE a.screening_id = %s AND t.slug = %s ORDER BY a.created_at
            """,
                    (RECORDINGS_BUCKET, *params),
                )
            ).fetchall()
            turns = await (
                await conn.execute(
                    """
                SELECT c.attempt_id, c.sequence_no, c.speaker, c.spoken_at,
                    c.turn_text, c.interrupted
                FROM call_transcript_turns c JOIN call_attempts a
                    ON (a.tenant_id, a.id) = (c.tenant_id, c.attempt_id)
                JOIN tenants t ON t.id = a.tenant_id
                WHERE a.screening_id = %s AND t.slug = %s ORDER BY a.created_at, c.sequence_no
            """,
                    params,
                )
            ).fetchall()
        for attempt in attempts:
            key = attempt.pop("recording")
            attempt["recording_file"] = str(RECORDINGS_DIR / key) if key else None
        latest = attempts[-1] if attempts else None
        outcome = latest["outcome"] if latest else None
        closure = latest["trace"].get("closure", {}) if latest else {}
        assessments = (
            latest["trace"].get("grading", {}).get("question_results", {}) if latest else {}
        )
        progress_by_position = {
            entry["position"]: entry
            for attempt in attempts
            for entry in attempt["trace"].get("progress", {}).values()
        }
        for answer in answers:
            final = assessments.get(str(answer["position"]), {})
            answer["post_call_status"] = final.get("status")
            answer["answer_date"] = final.get("answer_date")
            answer["call_time_ist"] = final.get("call_time_ist")
        scored = summary["scored_count"]
        total = summary["question_count"]
        # Older results stored the mean of answered questions in the aggregate score fields.
        scores = (
            calculate_scores(
                (row["category"], row["score"], row["post_call_status"] == "needs_review")
                for row in answers
            )
            if summary["grading_status"] in {"ready", "needs_review"}
            else None
        )
        if scores is not None:
            summary.update(
                overall_score=scores.overall,
                technical_score=scores.technical,
                general_score=scores.general,
            )
        reason = closure.get("reason", outcome)
        analysis = {
            "outcome": outcome,
            "close_reason": reason,
            "close_reason_text": closure.get("reason_text") or close_reason_text(reason),
            "active_language": closure.get("active_language"),
            "warning_count": closure.get("warning_count", 0),
            "scored": scored,
            "questions": total,
            "coverage_pct": round(scored * 100 / total, 2) if total else 0,
            "scored_answer_average": scores.scored_answer_average if scores else None,
            "full_screening_score": scores.overall if scores else None,
            "needs_review": [
                a["position"]
                for a in answers
                if a["answer_status"] == "needs_review"
                and a["post_call_status"] not in {"skipped", "no_answer"}
            ],
            "skipped": [
                a["position"]
                for a in answers
                if (
                    a["post_call_status"]
                    or progress_by_position.get(a["position"], {}).get("status")
                )
                == "skipped"
            ],
            "no_answer": [a["position"] for a in answers if a["post_call_status"] == "no_answer"],
            "pending_extraction": [
                a["position"]
                for a in answers
                if a["answer_status"] == "unanswered"
                and progress_by_position.get(a["position"], {}).get("evidence_turns")
            ],
            "unanswered": [
                a["position"]
                for a in answers
                if a["answer_status"] == "unanswered" and a["position"] not in progress_by_position
            ],
            "score_is_provisional": 0 < scored < total,
        }
        return {
            "screening": summary,
            "analysis": analysis,
            "answers": answers,
            "attempts": attempts,
            "transcript": turns,
        }
