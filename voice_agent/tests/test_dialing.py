"""Dial policy, carrier errors, voicemail, retries, stale calls and regrading (Plivo mocked)."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from ats_calls import (
    MOBILE,
    ORIGIN,
    Booking,
    accepted,
    ats_booking,
    detect_machine,
    live_settings,
    resume_with_new_booking,
    run,
)
from conftest import SharedDatabase
from pydantic import ValidationError

from voice_agent.adapters.jobs import DIAL_JOBS, GRADE_JOBS, Jobs
from voice_agent.adapters.plivo import DialRejected, DialRetryable, Plivo
from voice_agent.adapters.screenings import Screenings
from voice_agent.core.config import Settings, india_mobile
from voice_agent.modules.screening import call_service
from voice_agent.modules.screening.call_service import (
    CALL_NOT_STARTED,
    CARRIER_REJECTED,
    CARRIER_UNAVAILABLE,
    NOT_ALLOWED,
    NOT_MOBILE,
    STATUS_UNKNOWN,
)
from voice_agent.modules.screening.contracts import (
    GradeProposal,
    Job,
    ProposedGrades,
    QuestionProgress,
    TranscriptTurn,
)
from voice_agent.modules.screening.grading import grade
from voice_agent.modules.screening.session import Phase
from voice_agent.modules.screening.worker import Worker
from voice_agent.modules.screening_flows.carrier import FlowsCallService

OTHER_MOBILE = "+919876543211"
LANDLINE = "+912226500000"


def test_dial_policy_settings() -> None:
    assert live_settings().allowed_destinations() == set()
    with pytest.raises(ValidationError, match="allowlist dial policy"):
        live_settings(dial_policy="allowlist")
    assert live_settings(dial_policy="allowlist", test_numbers=MOBILE).allowed_destinations() == {
        MOBILE
    }
    with pytest.raises(ValidationError, match="VOICE_AGENT_DIAL_POLICY"):
        Settings(
            _env_file=None,
            **{
                key: value
                for key, value in live_settings(environment="production").model_dump().items()
                if key != "dial_policy"
            },
        )
    assert live_settings(environment="production").dial_policy == "any"


def test_only_indian_mobiles_can_be_dialed() -> None:
    assert india_mobile("+91 98765 43210") == MOBILE
    with pytest.raises(ValueError, match="mobile"):
        india_mobile(LANDLINE)
    with pytest.raises(ValueError, match="invalid"):
        india_mobile("+910000000000")


def test_plivo_requests_voicemail_detection_and_classifies_errors() -> None:
    async def exercise() -> None:
        statuses = [201, 429, 503, 400]
        sent: list[httpx.Request] = []

        def carrier(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(statuses.pop(0), json={"request_uuid": "fixture-request"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(carrier)) as client:
            plivo = Plivo(live_settings(), client)
            attempt = uuid4()
            assert await plivo.dial(attempt, MOBILE, 600) == "fixture-request"
            for error in (DialRetryable, DialRetryable, DialRejected):
                with pytest.raises(error):
                    await plivo.dial(attempt, MOBILE, 600)
        body = httpx.Response(200, content=sent[0].content).json()
        assert body["to"] == MOBILE
        assert body["machine_detection"] == "true"
        assert body["machine_detection_url"] == f"{ORIGIN}/plivo/machine/{attempt}"

    run(exercise())


def dial_job(booking: Booking, attempt_count: int = 1, max_attempts: int = 3) -> Job:
    return Job(
        id=uuid4(),
        lease_token=uuid4(),
        tenant_id=booking.tenant,
        job_type="dial_attempt",
        payload={},
        attempt_count=attempt_count,
        max_attempts=max_attempts,
    )


def handed_to_recruiter(state: dict[str, Any], alert: str) -> None:
    assert state["status"] == "needs_recruiter" and state["handoff_reason"] == "other"
    assert state["attempts"] == [("ended", "failed")]
    assert state["alerts"] == [alert]


@pytest.mark.integration
def test_any_policy_dials_confirmed_mobiles_and_refers_landlines(
    shared_database: SharedDatabase,
) -> None:
    async def exercise() -> None:
        sent: list[httpx.Request] = []

        def carrier(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return accepted(request)

        mobile = await ats_booking(shared_database, OTHER_MOBILE)
        settings = live_settings(test_numbers=MOBILE)
        assert await mobile.calls(settings, carrier).dial(dial_job(mobile), mobile.attempt)
        assert [httpx.Response(200, content=item.content).json()["to"] for item in sent] == [
            OTHER_MOBILE
        ]
        assert (await mobile.state())["attempts"] == [("dial_unknown", None)]

        landline = await ats_booking(shared_database, LANDLINE)
        assert await landline.calls(settings, carrier).dial(dial_job(landline), landline.attempt)
        assert len(sent) == 1
        handed_to_recruiter(await landline.state(), NOT_MOBILE)

    run(exercise())


@pytest.mark.integration
def test_allowlist_policy_keeps_dialing_only_test_numbers(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        settings = live_settings(dial_policy="allowlist", test_numbers=MOBILE)
        allowed = await ats_booking(shared_database, MOBILE)
        assert await allowed.calls(settings, accepted).dial(dial_job(allowed), allowed.attempt)
        assert (await allowed.state())["attempts"] == [("dial_unknown", None)]
        other = await ats_booking(shared_database, OTHER_MOBILE)
        assert await other.calls(settings, accepted).dial(dial_job(other), other.attempt)
        handed_to_recruiter(await other.state(), NOT_ALLOWED)

    run(exercise())


@pytest.mark.integration
def test_carrier_errors_retry_or_reach_a_recruiter(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        statuses = [429, 503, 201]

        def carrier(request: httpx.Request) -> httpx.Response:
            return httpx.Response(statuses.pop(0), json={"request_uuid": "fixture-request"})

        retried = await ats_booking(shared_database)
        calls = retried.calls(live_settings(), carrier)
        assert not await calls.dial(dial_job(retried, 1), retried.attempt)
        assert (await retried.state())["attempts"] == [("queued", None)]
        assert not await calls.dial(dial_job(retried, 2), retried.attempt)
        assert await calls.dial(dial_job(retried, 3), retried.attempt)
        assert (await retried.state())["attempts"] == [("dial_unknown", None)]

        def busy(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429)

        exhausted = await ats_booking(shared_database)
        await exhausted.calls(live_settings(), busy).dial(dial_job(exhausted, 3), exhausted.attempt)
        handed_to_recruiter(await exhausted.state(), CARRIER_UNAVAILABLE)

        def rejected(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400)

        refused = await ats_booking(shared_database)
        await refused.calls(live_settings(), rejected).dial(dial_job(refused), refused.attempt)
        handed_to_recruiter(await refused.state(), CARRIER_REJECTED)
        assert (await refused.state())["booking"] == "no_answer"

    run(exercise())


@pytest.mark.integration
def test_unanswered_calls_stop_after_four_attempts(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        booking = await ats_booking(shared_database)
        attempts = booking.attempts()
        target: UUID | None = booking.attempt
        for outcome in ("no_answer", "busy", "voicemail", "no_answer"):
            assert target is not None
            attempt = await attempts.get(target)
            assert attempt and await attempts.reserve(attempt)
            await attempts.finish(attempt, outcome)
            target = await booking.queued_retry()
        assert target is None
        state = await booking.state()
        assert len(state["attempts"]) == 4
        assert state["status"] == "awaiting_rebooking" and state["booking"] == "no_answer"
        assert state["follow_ups"] == [f"call_missed:{booking.booking}"]
        assert state["grades"] == []

    run(exercise())


@pytest.mark.integration
def test_callback_request_is_not_redialled(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        booking = await ats_booking(shared_database)
        await booking.answered()
        attempt = await booking.attempts().get(booking.attempt)
        assert attempt is not None
        await booking.attempts().finish(
            attempt,
            "callback_requested",
            closure={"reason": "candidate_unavailable", "screening_started_at": None},
        )
        state = await booking.state()
        assert state["attempts"] == [("ended", "callback_requested")]
        assert state["status"] == "awaiting_rebooking" and state["booking"] == "no_answer"
        assert state["follow_ups"] == [f"call_missed:{booking.booking}"]
        assert state["grades"] == []

    run(exercise())


@pytest.mark.integration
def test_silence_before_consent_is_retried_and_not_graded(
    shared_database: SharedDatabase,
) -> None:
    async def exercise() -> None:
        booking = await ats_booking(shared_database)
        await booking.answered()
        attempt = await booking.attempts().get(booking.attempt)
        assert attempt is not None
        await booking.attempts().finish(
            attempt, "timeout", closure={"reason": "inactivity", "screening_started_at": None}
        )
        state = await booking.state()
        assert state["attempts"] == [("ended", "no_answer"), ("queued", None)]
        assert state["grades"] == [] and state["status"] == "in_progress"

    run(exercise())


@pytest.mark.parametrize("confirms_name", [True, False])
def test_machine_detection_waits_for_a_person_to_confirm_their_name(
    monkeypatch: pytest.MonkeyPatch, confirms_name: bool
) -> None:
    monkeypatch.setattr(call_service, "VOICEMAIL_GRACE_SECONDS", 1.5)

    async def exercise() -> None:
        attempts, plivo = AsyncMock(), AsyncMock()
        calls = FlowsCallService(live_settings(), attempts, AsyncMock(), plivo, AsyncMock())
        attempt = Mock(id=uuid4(), provider_call_id="call")
        session = calls.sessions[attempt.id] = Mock(phase=Phase.IDENTITY)
        calls.active[attempt.id] = asyncio.Event()
        ending = asyncio.create_task(calls.voicemail(attempt))
        await asyncio.sleep(0)
        plivo.hangup.assert_not_awaited()
        if confirms_name:
            session.phase = Phase.WILLINGNESS
        await ending
        assert plivo.hangup.await_count == attempts.finish.await_count == (not confirms_name)
        assert calls.active[attempt.id].is_set() is not confirms_name

    run(exercise())


@pytest.mark.integration
def test_machine_detection_ends_the_call_as_voicemail(
    shared_database: SharedDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        hangups: list[httpx.Request] = []

        def carrier(request: httpx.Request) -> httpx.Response:
            hangups.append(request)
            return httpx.Response(204)

        booking = await ats_booking(shared_database)
        await booking.answered()
        attempt = await booking.attempts().get(booking.attempt)
        assert attempt and attempt.provider_call_id
        response = await detect_machine(booking, attempt.id, carrier, monkeypatch)
        assert response.status_code == 204
        assert [(item.method, item.url.path) for item in hangups] == [
            ("DELETE", f"/v1/Account/MAFIXTURE/Call/{attempt.provider_call_id}/")
        ]
        state = await booking.state()
        assert state["attempts"] == [("ended", "voicemail"), ("queued", None)]
        assert state["grades"] == []

    run(exercise())


@pytest.mark.integration
def test_declined_ring_is_retried_not_cancelled(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        booking = await ats_booking(shared_database)
        attempts = booking.attempts()
        attempt = await attempts.get(booking.attempt)
        assert attempt and await attempts.reserve(attempt)
        assert await attempts.bind(attempt, str(uuid4()), answered=False)
        ringing = await attempts.get(booking.attempt)
        assert ringing is not None
        await booking.calls(live_settings(), lambda _: httpx.Response(404)).terminal(
            ringing, "failed"
        )
        state = await booking.state()
        assert state["attempts"] == [("ended", "no_answer"), ("queued", None)]
        assert state["status"] == "booked" and state["alerts"] == []

    run(exercise())


@pytest.mark.integration
def test_sweeper_closes_calls_whose_hangup_was_lost(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        ringing, lost = await ats_booking(shared_database), await ats_booking(shared_database)
        for booking in (ringing, lost):
            attempts = booking.attempts()
            attempt = await attempts.get(booking.attempt)
            assert attempt and await attempts.reserve(attempt)
            assert await attempts.bind(attempt, str(uuid4()), answered=False)
        await ringing.rows(
            """UPDATE call_attempts SET dialed_at=now()-interval '40 minutes'
               WHERE id IN (%s,%s) RETURNING id""",
            ringing.attempt,
            lost.attempt,
        )
        [ringing_call] = await ringing.rows(
            "SELECT provider_call_id FROM call_attempts WHERE id=%s", ringing.attempt
        )

        def carrier(request: httpx.Request) -> httpx.Response:
            if ringing_call["provider_call_id"] in request.url.path:
                return httpx.Response(200, json={"hangup_cause_name": "No Answer"})
            return httpx.Response(404)

        await ringing.calls(live_settings(), carrier).sweep()
        assert (await ringing.state())["attempts"][0] == ("ended", "no_answer")
        state = await lost.state()
        assert state["attempts"] == [("ended", "failed")]
        assert state["status"] == "needs_recruiter" and state["handoff_reason"] == (
            "delivery_unknown"
        )
        assert state["alerts"] == [STATUS_UNKNOWN]

    run(exercise())


@pytest.mark.integration
def test_sweeper_fetches_a_carrier_record_that_came_late(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        late, withdrawn = await ats_booking(shared_database), await ats_booking(shared_database)
        for booking, trace in (
            (late, '{"closure": {"reason": "disconnected"}}'),
            (withdrawn, "{}"),
        ):
            await booking.answered()
            await booking.rows(
                """UPDATE call_attempts SET status='ended',outcome='disconnected',trace=%s::jsonb,
                       ended_at=now()-interval '5 minutes' WHERE id=%s RETURNING id""",
                trace,
                booking.attempt,
            )
        asked: list[str] = []

        def carrier(request: httpx.Request) -> httpx.Response:
            asked.append(request.url.path)
            return httpx.Response(200, json={"hangup_source": "Callee"})

        query = "SELECT trace->'carrier' AS carrier,provider_call_id FROM call_attempts WHERE id=%s"
        calls = late.calls(live_settings(), carrier)
        await calls.sweep()
        await calls.sweep()
        [found] = await late.rows(query, late.attempt)
        [erased] = await late.rows(query, withdrawn.attempt)
        assert found["carrier"] == {"hangup_source": "Callee"}
        assert sum(path.endswith(f"/{found['provider_call_id']}/") for path in asked) == 1
        assert erased["carrier"] is None
        assert not any(erased["provider_call_id"] in path for path in asked)

    run(exercise())


async def answer(booking: Booking, attempt_id: UUID, position: int, text: str) -> None:
    attempt = await booking.attempts().get(attempt_id)
    assert attempt is not None
    screenings = Screenings(booking.db)
    sequence = await screenings.next_sequence(attempt)
    await screenings.transcript(
        attempt,
        TranscriptTurn(
            sequence_no=sequence,
            speaker="candidate",
            spoken_at=datetime.now(UTC),
            turn_text=text,
        ),
    )
    assert await screenings.save_progress(
        attempt,
        QuestionProgress(position=position, status="answered", evidence_turns=[sequence]),
        previous=None,
    )


async def grade_next(booking: Booking) -> None:
    jobs = Jobs(booking.db, ats_enabled=True)
    [queued] = await booking.rows(
        """SELECT id FROM workflow_jobs WHERE tenant_id=%s AND job_type='grade_screening'
           AND status='queued'""",
        booking.tenant,
    )
    job = await jobs.claim(GRADE_JOBS, booking.tenant, queued["id"])
    assert job is not None

    async def no_provider(_provider: str) -> None:
        return None

    await grade(Screenings(booking.db), job, booking.screening, no_provider)
    assert await jobs.finish(job)


@pytest.mark.integration
def test_interrupted_screening_is_graded_when_reconnects_go_unanswered(
    shared_database: SharedDatabase,
) -> None:
    async def exercise() -> None:
        booking = await ats_booking(shared_database)
        attempts = booking.attempts()
        await booking.answered()
        await answer(booking, booking.attempt, 1, "I added an index and measured p95 latency.")
        dropped = await attempts.get(booking.attempt)
        assert dropped is not None
        started = datetime.now(UTC).isoformat()
        await attempts.finish(
            dropped,
            "disconnected",
            closure={"screening_started_at": started, "duration_seconds": 600},
        )
        calls = booking.calls(live_settings(), accepted)
        while retry := await booking.queued_retry():
            unanswered = await attempts.get(retry)
            assert unanswered
            # Every callback continues, even when the one before it rang out.
            session = await calls.new_session(unanswered)
            assert session.question and session.question.position == 2
            assert "We'd covered 1 of the 2 questions" in session.consent_prompt()
            assert "about 9 minutes left" in session.consent_prompt()
            assert await attempts.reserve(unanswered)
            await attempts.finish(unanswered, "no_answer")
        state = await booking.state()
        assert state["attempts"][0] == ("ended", "disconnected") and len(state["attempts"]) == 4
        assert state["status"] == "needs_recruiter" and len(state["grades"]) == 1
        assert state["follow_ups"] == [f"call_interrupted:{booking.booking}"]

    run(exercise())


@pytest.mark.integration
def test_rescheduled_screening_starts_again_and_is_regraded(
    shared_database: SharedDatabase,
) -> None:
    async def exercise() -> None:
        booking = await ats_booking(shared_database)
        attempts = booking.attempts()
        await booking.answered()
        await answer(booking, booking.attempt, 1, "I added an index and measured p95 latency.")
        first = await attempts.get(booking.attempt)
        assert first is not None
        started = datetime.now(UTC) - timedelta(minutes=20)
        await attempts.finish(
            first,
            "disconnected",
            closure={"screening_started_at": started.isoformat(), "duration_seconds": 600},
        )
        assert (await booking.state())["status"] == "needs_recruiter"
        await grade_next(booking)
        assert (await booking.state())["grading_status"] == "ready"
        second = await resume_with_new_booking(booking)
        await booking.answered(second)
        resumed = await attempts.get(second)
        assert resumed is not None
        session = await booking.calls(live_settings(), accepted).new_session(resumed)
        assert session.question and session.question.position == 1
        assert session.resume_deadline is None and session.snapshot.restarted
        await answer(booking, second, 1, "I moved the report to a background job.")
        await answer(booking, second, 2, "Yes, I can work from Mumbai.")
        await attempts.finish(
            resumed,
            "completed",
            closure={"screening_started_at": datetime.now(UTC).isoformat()},
        )
        state = await booking.state()
        assert state["status"] == "completed" and state["finalized_at"] is not None
        assert state["grades"] == [
            f"grade:{booking.screening}:{booking.attempt}",
            f"grade:{booking.screening}:{second}",
        ]
        await grade_next(booking)
        state = await booking.state()
        assert state["grading_status"] == "ready" and state["grading_revision"] == 2
        sources = await booking.rows(
            "SELECT DISTINCT answer_attempt_id AS id FROM screening_items WHERE screening_id=%s",
            booking.screening,
        )
        assert [row["id"] for row in sources] == [second]

    run(exercise())


@pytest.mark.integration
def test_dial_job_out_of_retries_goes_to_a_recruiter(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        def broken(request: httpx.Request) -> httpx.Response:
            raise RuntimeError("carrier client failure")

        for dialed in (False, True):
            booking = await ats_booking(shared_database)
            calls = booking.calls(live_settings(), broken)
            if not dialed:
                calls.voice.read = AsyncMock(side_effect=RuntimeError("settings unavailable"))
            jobs = Jobs(booking.db, ats_enabled=True)
            [row] = await booking.rows(
                """UPDATE workflow_jobs SET run_at=now(),max_attempts=1 WHERE tenant_id=%s
                   AND job_type='dial_attempt' RETURNING id""",
                booking.tenant,
            )
            job = await jobs.claim(DIAL_JOBS, booking.tenant, row["id"])
            assert job is not None
            await Worker(jobs, calls, Screenings(booking.db), AsyncMock()).execute(job, None)
            state = await booking.state()
            assert state["attempts"] == [("ended", "failed")]
            assert state["status"] == "needs_recruiter" and state["booking"] == "no_answer"
            assert state["handoff_reason"] == ("delivery_unknown" if dialed else "other")
            assert state["alerts"] == [STATUS_UNKNOWN if dialed else CALL_NOT_STARTED]

    run(exercise())


@pytest.mark.integration
def test_declined_or_withdrawn_calls_keep_no_transcript(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        started = datetime.now(UTC).isoformat()
        for outcome, reason, screening_started, kept in (
            ("consent_withdrawn", "consent_withdrawn", started, False),
            ("declined", "declined", None, False),
            ("declined", "candidate_ended", started, True),
        ):
            booking = await ats_booking(shared_database)
            await booking.answered()
            await answer(booking, booking.attempt, 1, "I added an index.")
            attempt = await booking.attempts().get(booking.attempt)
            assert attempt is not None
            await booking.attempts().finish(
                attempt,
                outcome,
                closure={"reason": reason, "screening_started_at": screening_started},
            )
            turns = await booking.rows(
                "SELECT 1 FROM call_transcript_turns WHERE attempt_id=%s", booking.attempt
            )
            assert bool(turns) is kept, outcome

    run(exercise())


@pytest.mark.integration
def test_unassessed_answers_hold_the_screening_for_review(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        booking = await ats_booking(shared_database)
        await booking.answered()
        await answer(booking, booking.attempt, 1, "I added an index and measured p95 latency.")
        await answer(booking, booking.attempt, 2, "Yes, I can work from Mumbai.")
        attempt = await booking.attempts().get(booking.attempt)
        assert attempt is not None
        await booking.attempts().finish(
            attempt, "completed", closure={"screening_started_at": datetime.now(UTC).isoformat()}
        )

        class SkipsTheFirstQuestion:
            async def propose(self, _model: str, _prompt: str, data: Any, **_: Any) -> Any:
                return ProposedGrades(
                    grades=[
                        GradeProposal(
                            position=item["question"]["position"],
                            status="answered",
                            awards=[c["points"] for c in item["question"]["rubric"]],
                            reason="Clear, specific answer.",
                            evidence_turns=item["allowed_evidence_turns"],
                            answer_value=True,
                            answer_date=None,
                        )
                        for item in data["answers"]
                        if item["question"]["position"] != 1
                    ]
                ), {}

        jobs = Jobs(booking.db, ats_enabled=True)
        [queued] = await booking.rows(
            """SELECT id FROM workflow_jobs WHERE tenant_id=%s AND job_type='grade_screening'""",
            booking.tenant,
        )
        job = await jobs.claim(GRADE_JOBS, booking.tenant, queued["id"])
        assert job is not None

        async def grader(_provider: str) -> SkipsTheFirstQuestion:
            return SkipsTheFirstQuestion()

        await grade(Screenings(booking.db), job, booking.screening, grader)
        [screening] = await booking.rows(
            """SELECT grading_status,overall_score,scored_count FROM screenings WHERE id=%s""",
            booking.screening,
        )
        assert screening == {
            "grading_status": "needs_review",
            "overall_score": Decimal("100.00"),
            "scored_count": 1,
        }
        # A later failed regrade does not hide the published result.
        await Screenings(booking.db).grading_failed(job, booking.screening)
        assert (await booking.state())["grading_status"] == "needs_review"

    run(exercise())
