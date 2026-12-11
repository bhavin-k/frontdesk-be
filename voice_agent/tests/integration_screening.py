"""Run explicitly against a dedicated local test database with the voice settings."""

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from voice_agent.adapters.attempts import Attempts
from voice_agent.adapters.database import Database, initialize_database
from voice_agent.adapters.fixtures import seed
from voice_agent.adapters.jobs import DIAL_JOBS, GRADE_JOBS
from voice_agent.adapters.recordings import RecordingAsset
from voice_agent.adapters.voice_settings import VoiceModels
from voice_agent.cli import BASELINE, FAKE_NUMBER, FIXTURE
from voice_agent.core.config import Settings
from voice_agent.main import build_worker
from voice_agent.modules.screening.contracts import (
    CloseReason,
    GradeProposal,
    OpeningConfirmation,
    ProposedGrades,
    QuestionResolution,
    ScreeningFixture,
)
from voice_agent.modules.screening.session import SaveFailure


@pytest.mark.integration
def test_fixture_call_and_grading_after_restarting_worker(tmp_path: Path) -> None:
    """Exercise the locked schema, consent gate, dedupe, transcript and job recovery."""
    asyncio.run(exercise(tmp_path), loop_factory=asyncio.SelectorEventLoop)


async def exercise(tmp_path: Path) -> None:
    settings = Settings(mode="fake", credential_key=SecretStr(Fernet.generate_key().decode()))
    assert settings.secret_database_url().endswith("/frontdesk_voice_test")
    await initialize_database(settings, BASELINE)
    owner = Database(settings.secret_database_url(owner=True))
    fixture = ScreeningFixture.model_validate_json(FIXTURE.read_bytes())
    fixture.allowed_languages = ["hi-IN", "en-IN"]
    async with httpx.AsyncClient(trust_env=False) as client:
        database, first = build_worker(settings, client)
        attempts = Attempts(database)
        declined, no_consent = await seed(
            owner,
            fixture,
            FAKE_NUMBER,
            settings.sarvam_voice,
            None,
            accepted=False,
        )
        with pytest.raises(ValueError, match="accepted consent"):
            await attempts.queue(declined, no_consent)
        screening, booking = await seed(
            owner,
            fixture,
            FAKE_NUMBER,
            settings.sarvam_voice,
            None,
            accepted=True,
        )
        attempt_id = await attempts.queue(screening, booking)
        assert await attempts.queue(screening, booking) == attempt_id
        assert await first.one(DIAL_JOBS)
        attempt = await attempts.get(attempt_id)
        assert attempt is not None
        before_grading = await first.screenings.result(screening)
        snapshot = await first.screenings.snapshot(attempt.tenant_id, screening)
        assert snapshot.config.allowed_languages == ["hi-IN", "en-IN"]
        assert all(item["answer_value"] is None for item in before_grading["answers"])
        assert all(item["answer_status"] == "unanswered" for item in before_grading["answers"])
        progress = before_grading["attempts"][0]["trace"]["progress"]
        assert len(progress) == 2
        assert all(
            set(item) == {"position", "status", "evidence_turns"} for item in progress.values()
        )
        saved = await first.screenings.saved_progress(attempt)
        first_answer = next(item for item in saved if item.position == 1)
        assert first_answer.status == "answered"
        evidence = await first.screenings.answer_turns(attempt, [1, *first_answer.evidence_turns])
        assert [item.turn for item in evidence] == first_answer.evidence_turns
        assert evidence[0].text == "I added an index and measured p95 before and after the change."
        _, transcripts, _, _ = await first.screenings.evidence(attempt.tenant_id, screening)
        expected = [
            turn for turn in transcripts[attempt.id] if turn.sequence_no >= evidence[0].turn
        ]
        turns = await first.screenings.transcript_since(attempt, expected[0].spoken_at, limit=2)
        assert len(turns) == 2
        assert turns == expected[:2]
        await attempts.finish(attempt, "completed")
        await attempts.save_trace(attempt, "live", {"events": [{"event": "test_metric"}]})
        await attempts.save_trace(attempt, "carrier", {"billed_duration": 0})
        trace = await attempts.trace(attempt.id)
        assert trace is not None
        assert trace["trace"]["live"]["events"][0]["event"] == "test_metric"
        assert trace["trace"]["carrier"]["billed_duration"] == 0

        held = await first.jobs.claim(GRADE_JOBS)
        assert held is not None
        async with database.transaction() as conn:
            await conn.execute(
                "UPDATE workflow_jobs SET leased_until = now() WHERE id = %s",
                (held.id,),
            )

        _, restarted = build_worker(settings, client)

        class Scorer:
            async def propose(self, model: str, prompt: str, data: dict, *, reasoning=None):
                assert all(
                    item["extract_answer"] and "value" not in item for item in data["answers"]
                )
                assert all(item["call_time_ist"].endswith("+05:30") for item in data["answers"])
                proposed = []
                batch = data["answers"]
                # Simulate an omitted item in the two-question fixture's first response.
                for answer in batch[:1] if len(batch) == 2 else batch:
                    evidence = answer["candidate_evidence"][-1]
                    question = answer["question"]
                    speech = evidence["turn_text"]
                    status, reason = "answered", "Scripted fixture evidence."
                    points = [criterion["points"] for criterion in question["rubric"]]
                    value = True if question["answer_type"] == "yes_no" else speech
                    answer_date = None
                    if speech == "I don't have an answer for that one.":
                        status, reason = "no_answer", "The candidate said they could not answer."
                        points, value = [], None
                    elif speech == "I started by checking the requested operation.":
                        status, reason = (
                            "insufficient",
                            "The candidate started an example before the cutoff.",
                        )
                        points, value = [], None
                    elif speech == "Please skip this question.":
                        status, reason = "skipped", "The candidate asked to skip."
                        points, value = [], None
                    elif speech == "Then I would compare query timings before and after.":
                        assert len(answer["candidate_evidence"]) == 2
                        assert answer["candidate_evidence"][0]["turn_text"] == (
                            "I would add an index to the filter column."
                        )
                        points = [50, 50]
                        value = "Add an index and compare query timings before and after."
                    elif speech == "I can start on 1 February 2027.":
                        answer_date = date(2027, 2, 1)
                    proposed.append(
                        GradeProposal(
                            position=question["position"],
                            status=status,
                            awards=points,
                            reason=reason,
                            evidence_turns=[evidence["sequence_no"]],
                            answer_value=value,
                            answer_date=answer_date,
                        )
                    )
                return ProposedGrades(grades=proposed), {
                    "model": model,
                    "usage": {"prompt_tokens": 100},
                    "latency_ms": 10,
                }

        async def grader(_provider):
            return Scorer()

        restarted.grader = grader
        assert await restarted.one(GRADE_JOBS)
        result = await restarted.screenings.result(screening)
        assert result["screening"]["status"] == "completed"
        assert result["screening"]["grading_status"] == "ready"
        assert result["screening"]["scored_count"] == 2
        assert result["screening"]["overall_score"] == Decimal("100.00")
        assert result["screening"]["technical_score"] == Decimal("100.00")
        assert result["screening"]["general_score"] == Decimal("100.00")
        assert {row["speaker"] for row in result["transcript"]} == {"agent", "candidate"}
        assert len(result["attempts"]) == 1
        assert result["attempts"][0]["trace"]["grading"]["usage"]["prompt_tokens"] == 100
        retry = result["attempts"][0]["trace"]["grading"]["missing_questions_retry"]
        assert retry["positions"] == [2]
        assert retry["usage"]["prompt_tokens"] == 100
        assert all(row["answer_status"] == "confirmed" for row in result["answers"])
        assert all(row["answer_value"] is not None for row in result["answers"])
        assert all(row["grade_awards"] for row in result["answers"])
        assert len({row["evidence"][0]["sequence_no"] for row in result["answers"]}) == 2
        assert not await first.jobs.finish(held)

        screening, booking = await seed(
            owner,
            fixture,
            FAKE_NUMBER,
            settings.sarvam_voice,
            None,
            accepted=True,
            record_audio=True,
        )
        attempt_id = await attempts.queue(screening, booking)
        attempt = await attempts.get(attempt_id)
        assert attempt is not None
        assert await attempts.reserve(attempt)
        assert await attempts.bind(attempt, str(uuid4()), answered=True)
        recording = RecordingAsset(tmp_path / f"{attempt_id}.wav", 100, b"\x00" * 32)
        await attempts.finish(attempt, "declined", recording=recording)
        result = await restarted.screenings.result(screening)
        assert Path(result["attempts"][0]["recording_file"]).name == recording.path.name
        assert not await restarted.one(GRADE_JOBS)
        assert await restarted.one(DIAL_JOBS)

        screening, booking = await seed(
            owner, fixture, FAKE_NUMBER, settings.sarvam_voice, None, accepted=True
        )
        attempt_id = await attempts.queue(screening, booking)
        attempt = await attempts.get(attempt_id)
        assert attempt and await attempts.reserve(attempt)
        assert await attempts.bind(attempt, str(uuid4()), answered=True)
        session = await restarted.calls.new_session(attempt)
        assert session.language == "en-IN"
        session.candidate_turn()
        assert session.off_topic_warning() == 1
        assert session.off_topic_warning() is None
        await session.record("agent", session.opening_prompt())
        session.candidate_turn()
        assert session.confirm_opening(OpeningConfirmation(gate="identity"))
        await session.record("agent", session.opening_prompt())
        session.candidate_turn()
        assert session.confirm_opening(OpeningConfirmation(gate="willingness"))
        assert session.question
        await session.record("agent", session.question.prompt_text)
        session.candidate_turn()
        await session.record("candidate", "I don't have an answer for that one.")
        assert await session.resolve(QuestionResolution(position=1, status="no_answer")) is None
        assert session.question and session.question.position == 2
        await session.record("agent", session.question.prompt_text)
        session.candidate_turn()
        await session.record("candidate", "I started by checking the requested operation.")
        assert session.request_close(CloseReason.CANDIDATE_ENDED)
        partial = session.partial_answer()
        assert partial
        await attempts.finish(
            attempt,
            "declined",
            closure={
                "reason": "candidate_ended",
                "screening_started_at": datetime.now(UTC).isoformat(),
                "active_language": session.language,
                "warning_count": session.warning_count,
            },
            partial=partial,
        )
        assert await restarted.one(GRADE_JOBS)
        result = await restarted.screenings.result(screening)
        assert result["analysis"]["close_reason"] == "candidate_ended"
        assert result["analysis"]["active_language"] == "en-IN"
        assert result["analysis"]["warning_count"] == 1
        assert result["analysis"]["needs_review"] == [2]
        assert result["analysis"]["no_answer"] == [1]
        assert result["analysis"]["unanswered"] == []
        assert result["analysis"]["coverage_pct"] == 0
        assert result["screening"]["grading_status"] == "ready"
        assert result["analysis"]["full_screening_score"] == Decimal("0.00")
        assert result["analysis"]["scored_answer_average"] is None
        assert result["answers"][0]["grade_reason"] == "The candidate said they could not answer."
        assert result["answers"][0]["answer_value"] is None
        answer = result["answers"][1]
        assert answer["score"] is None
        assert answer["grade_reason"] == "The candidate started an example before the cutoff."
        assert answer["evidence"][0]["sequence_no"] == partial.evidence_turns[0]
        assert await restarted.one(DIAL_JOBS)

        voice = first.calls.voice
        api_key = SecretStr("offline-provider-credential")
        await voice.save_key(api_key)
        models = VoiceModels(frp="gemma4", tts="bulbul:v3", voice="shubh")
        await voice.save_models(models)
        saved = await voice.read()
        assert voice.key(saved) == api_key
        assert saved.credential and api_key.get_secret_value() not in saved.credential
        assert saved.credential_sha256 == sha256(api_key.get_secret_value().encode()).hexdigest()
        assert voice.models(saved) == models
        five = ScreeningFixture.model_validate_json(
            FIXTURE.with_name("screening_five_questions.json").read_bytes()
        )
        screening, booking = await seed(
            owner, five, FAKE_NUMBER, models.voice, None, accepted=True, models=models
        )
        result = await restarted.screenings.result(screening)
        assert len(result["answers"]) == 5
        assert result["screening"]["duration_seconds"] == 300
        assert result["screening"]["models"]["tts"] == "bulbul:v3"

        attempt_id = await attempts.queue(screening, booking)
        attempt = await attempts.get(attempt_id)
        assert attempt and await attempts.reserve(attempt)
        assert await attempts.bind(attempt, str(uuid4()), answered=True)
        session = await restarted.calls.new_session(attempt)
        for gate in ("identity", "willingness"):
            await session.record("agent", session.opening_prompt())
            session.candidate_turn()
            assert session.confirm_opening(OpeningConfirmation(gate=gate))
        for speech, status in (
            ("Please skip this question.", "answered"),
            ("I would add an index to the filter column.", "insufficient"),
            ("I don't have an answer for that one.", "no_answer"),
            ("My notice period is two months.", "answered"),
            ("I can start on 1 February 2027.", "answered"),
        ):
            question = session.question
            assert question
            await session.record("agent", question.prompt_text)
            session.candidate_turn()
            await session.record("candidate", speech)
            assert (
                await session.resolve(QuestionResolution(position=question.position, status=status))
                is None
            )
            if question.position == 2:
                assert session.question
                await session.record("agent", session.question.prompt_text, interrupted=True)
                session.candidate_turn()
                await session.record(
                    "candidate", "Then I would compare query timings before and after."
                )
                assert (
                    await session.resolve(QuestionResolution(position=3, status="answered"))
                    is SaveFailure.QUESTION_NOT_PRESENTED
                )
        pending = next(
            item
            for item in await restarted.screenings.saved_progress(attempt)
            if item.position == 3
        )
        session.candidate_turn()
        assert await session.revisit(3) == 3
        assert session.question
        await session.record("agent", session.question.prompt_text)
        session.candidate_turn()
        await session.record(
            "candidate", "I would verify the success response and the persisted record."
        )
        assert await session.resolve(QuestionResolution(position=3, status="answered")) is None
        updated = next(
            item
            for item in await restarted.screenings.saved_progress(attempt)
            if item.position == 3
        )
        assert updated.status == "answered"
        assert updated.evidence_turns[:-1] == pending.evidence_turns
        await attempts.finish(
            attempt, "completed", closure={"late_evidence": session.late_evidence()}
        )
        assert await restarted.one(GRADE_JOBS)
        result = await restarted.screenings.result(screening)
        assert result["analysis"]["skipped"] == [1]
        assert result["analysis"]["full_screening_score"] == Decimal("80.00")
        assert result["analysis"]["scored_answer_average"] == Decimal("100.00")
        assert result["screening"]["technical_score"] == Decimal("66.67")
        assert result["screening"]["general_score"] == Decimal("100.00")
        assert result["attempts"][0]["trace"]["progress"]["2"]["status"] == "insufficient"
        assert result["answers"][1]["post_call_status"] == "answered"
        assert result["answers"][1]["score"] == Decimal("100.00")
        joining = result["answers"][4]
        assert joining["answer_value"] == "I can start on 1 February 2027."
        assert joining["answer_date"] == "2027-02-01"
        assert joining["call_time_ist"].endswith("+05:30")
        assert await restarted.one(DIAL_JOBS)
