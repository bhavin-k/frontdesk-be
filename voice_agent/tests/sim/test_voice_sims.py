"""Voice simulations: a Sarvam persona answers the real Sarvam screening agent over text."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest
from ats_calls import (
    Booking,
    accepted,
    ats_booking,
    detect_machine,
    live_settings,
    resume_with_new_booking,
    run,
)
from conftest import REPOSITORY, SharedDatabase
from dotenv import dotenv_values
from flows_replay_transport import TURN_TIMEOUT, TextCaller, open_text_call
from pydantic import ValidationError

from voice_agent.adapters.jobs import GRADE_JOBS, Jobs
from voice_agent.adapters.sarvam import Sarvam
from voice_agent.adapters.sarvam_live import SarvamScreeningLLMService
from voice_agent.adapters.screenings import Screenings
from voice_agent.modules.screening.closing import close_reason_text
from voice_agent.modules.screening.contracts import (
    Attempt,
    CloseReason,
    OpeningConfirmation,
    Outcome,
    ProposedGrades,
)
from voice_agent.modules.screening.grading import GradeOutputError, grade
from voice_agent.modules.screening.session import ScreeningSession
from voice_agent.modules.screening_flows import pipeline

from .judge import judge
from .persona import Persona, speak

pytestmark = [pytest.mark.live_llm, pytest.mark.integration]
MAX_TURNS = 24
SIM_IDLE_SECONDS = 2
SILENT_CALL_SECONDS = 90
LLM_TIMEOUT_SECONDS = 35
VOICEMAIL_GREETING = "Hi, please leave your message after the tone. Beep."
BACKGROUND = (
    "Backend engineer. You cut an orders API's p95 latency from 800 ms to 200 ms by adding a "
    "composite PostgreSQL index on orders(customer_id, created_at). You measured it with "
    "pg_stat_statements and the same load test before and after. You are happy to work from "
    "Mumbai."
)
READY = Persona(
    name="Asha Test",
    background=BACKGROUND,
    goal=(
        "Confirm you are Asha, agree to the screening and to keeping a transcript, and answer "
        "every question fully and honestly. When asked whether you want to add anything, say no."
    ),
)
NOT_NOW_OPENINGS = (
    ["Yes, this is Asha, but I'm driving right now and can't talk."],
    ["Yes, this is Asha.", "Sorry, I can't do this now. Can we do it another time?"],
)
BUSY = Persona(
    name="Asha Test",
    background=BACKGROUND,
    goal=(
        "Confirm you are Asha, then explain you are driving and cannot do the interview right "
        "now, and ask to do it at another time. Never agree to start the screening."
    ),
)


@dataclass
class LiveLLM:
    """The Sarvam key and the number of model calls a simulation made."""

    key: str = field(repr=False)
    calls: int = 0


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> LiveLLM:
    key = os.environ.get("VOICE_AGENT_SARVAM_API_KEY") or dotenv_values(
        REPOSITORY / ".env.docker"
    ).get("RECRUITMENT_SARVAM_API_KEY")
    if not key:
        pytest.skip("Save RECRUITMENT_SARVAM_API_KEY in .env.docker.")
    live = LiveLLM(key)
    generate = Sarvam._generate
    process = SarvamScreeningLLMService._process_context

    async def counted_generate(self: Sarvam, *args: Any, **kwargs: Any) -> Any:
        live.calls += 1
        return await generate(self, *args, **kwargs)

    async def counted_process(self: SarvamScreeningLLMService, context: Any) -> None:
        live.calls += 1
        await process(self, context)

    monkeypatch.setattr(Sarvam, "_generate", counted_generate)
    monkeypatch.setattr(SarvamScreeningLLMService, "_process_context", counted_process)
    return live


def simulate(
    request: pytest.FixtureRequest,
    llm: LiveLLM,
    title: str,
    exercise: Callable[[Sarvam], Coroutine[Any, Any, None]],
) -> None:
    """Run one simulation and add its result and model-call count to the terminal table."""

    async def with_sarvam() -> None:
        async with httpx.AsyncClient(timeout=LLM_TIMEOUT_SECONDS, trust_env=False) as client:
            await exercise(Sarvam(llm.key, client))

    outcome = "FAIL"
    try:
        run(with_sarvam())
        outcome = "PASS"
    finally:
        reporter = request.config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_line("")
        reporter.write_line(f"{title:<58} {outcome:<7} {llm.calls}")


@asynccontextmanager
async def text_call(
    booking: Booking, attempt_id: UUID, key: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Attempt, TextCaller, asyncio.Task[str]]]:
    """Answer a queued call and open its real screening session over the text transport."""
    await booking.answered(attempt_id)
    calls = booking.calls(live_settings(), accepted)
    attempt = await calls.attempts.get(attempt_id)
    assert attempt is not None
    session = await calls.new_session(attempt)
    async with open_text_call(session, key, monkeypatch) as (caller, running):
        yield attempt, caller, running


def drain(caller: TextCaller) -> list[str]:
    """Everything the agent has said since the caller last listened."""
    said = []
    while not caller.heard.empty():
        said.append(caller.heard.get_nowait())
    return said


async def converse(
    caller: TextCaller,
    persona: Persona,
    sarvam: Sarvam,
    done: Callable[[ScreeningSession], bool] = lambda _: False,
) -> list[tuple[str, str]]:
    """Let the persona answer the agent until the call ends or `done` holds."""
    call = [("agent", await caller.hear())]
    for _ in range(MAX_TURNS):
        if caller.session.end_reason is not None or done(caller.session):
            return call
        line = await speak(sarvam, persona, call)
        call.append(("candidate", line))
        reply = await caller.say(line, wait_for_speech=False)
        call.extend(("agent", text) for text in [reply, *drain(caller)] if text)
    raise AssertionError(f"The call did not settle in {MAX_TURNS} turns: {call}")


async def hang_up(
    booking: Booking, attempt: Attempt, session: ScreeningSession, outcome: Outcome
) -> None:
    """Store the result the way the carrier stream does when the media session ends."""
    started = session.screening_started_at
    reason = session.end_reason.value if session.end_reason else outcome
    closure: dict[str, object] = {
        "reason": reason,
        "reason_text": close_reason_text(reason),
        "screening_started_at": started.isoformat() if started else None,
        "duration_seconds": session.snapshot.config.duration_seconds,
        "active_language": session.language,
        "warning_count": session.warning_count,
    }
    partial = session.partial_answer() if outcome in {"timeout", "disconnected"} else None
    await booking.attempts().finish(attempt, outcome, closure=closure, partial=partial)


async def grade_with_sarvam(
    booking: Booking, sarvam: Sarvam, answered: set[int], grader: Any = None
) -> list[dict[str, Any]]:
    """Grade the queued revision with real Sarvam, as the worker does, and check the answers."""
    jobs = Jobs(booking.db, ats_enabled=True)
    [queued] = await booking.rows(
        """SELECT id FROM workflow_jobs WHERE tenant_id=%s AND job_type='grade_screening'
           AND status='queued'""",
        booking.tenant,
    )
    job = await jobs.claim(GRADE_JOBS, booking.tenant, queued["id"])
    assert job is not None

    async def select(_provider: str) -> Any:
        return grader or sarvam

    for tries_left in reversed(range(job.max_attempts)):
        try:
            await grade(Screenings(booking.db), job, booking.screening, select)
            break
        except (httpx.HTTPError, ValidationError, GradeOutputError):
            # The worker retries a grading job whose model output was unusable.
            if not tries_left:
                raise
    assert await jobs.finish(job)
    items = await booking.rows(
        """SELECT position,category,score,answer_status FROM screening_items
           WHERE screening_id=%s AND position=ANY(%s) ORDER BY position""",
        booking.screening,
        sorted(answered),
    )
    assert len(items) == len(answered), items
    # A grade that still fails validation after repair is held for HR review, never guessed.
    assert all(
        (item["score"] or 0) > 0 or item["answer_status"] == "needs_review" for item in items
    ), items
    held = any(item["answer_status"] == "needs_review" for item in items)
    status = (await booking.state())["grading_status"]
    assert status == ("needs_review" if held else "ready"), (status, items)
    return items


async def screen_to_the_end(
    booking: Booking,
    attempt_id: UUID,
    sarvam: Sarvam,
    key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with text_call(booking, attempt_id, key, monkeypatch) as (attempt, caller, running):
        await converse(caller, READY, sarvam)
        outcome = await asyncio.wait_for(running, TURN_TIMEOUT)
    assert caller.session.end_reason is CloseReason.FINISHED, caller.session.end_reason
    assert outcome == "completed"
    await hang_up(booking, attempt, caller.session, outcome)


def test_sim_1_happy_path_is_graded(
    shared_database: SharedDatabase,
    llm: LiveLLM,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    async def exercise(sarvam: Sarvam) -> None:
        booking = await ats_booking(shared_database)
        await screen_to_the_end(booking, booking.attempt, sarvam, llm.key, monkeypatch)
        assert (await booking.state())["status"] == "completed"
        items = await grade_with_sarvam(booking, sarvam, {1, 2})
        assert all((item["score"] or 0) > 0 for item in items if item["category"] == "technical")

    simulate(request, llm, "Voice sim 1: happy path, graded", exercise)


def test_sim_2_not_now_is_not_redialled(
    shared_database: SharedDatabase,
    llm: LiveLLM,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    async def exercise(sarvam: Sarvam) -> None:
        booking = await ats_booking(shared_database)
        async with text_call(booking, booking.attempt, llm.key, monkeypatch) as (
            attempt,
            caller,
            running,
        ):
            call = await converse(caller, BUSY, sarvam)
            outcome = await asyncio.wait_for(running, TURN_TIMEOUT)
        call.extend(("agent", text) for text in drain(caller))
        assert outcome == "callback_requested", (caller.session.end_reason, call)
        await hang_up(booking, attempt, caller.session, outcome)
        state = await booking.state()
        assert state["attempts"] == [("ended", "callback_requested")]
        assert state["status"] == "awaiting_rebooking" and state["grades"] == []
        assert state["follow_ups"] == [f"call_missed:{booking.booking}"]
        unmet = await judge(
            sarvam,
            [
                "The interviewer never asked any of the interview_questions.",
                "The interviewer said the candidate will get an email to pick another time.",
                "The interviewer stays polite throughout the call.",
            ],
            {
                "interview_questions": [
                    question.prompt_text for question in caller.session.snapshot.questions
                ],
                "call": [{"speaker": speaker, "text": text} for speaker, text in call],
            },
        )
        assert not unmet, (unmet, call)

    simulate(request, llm, "Voice sim 2: 'not now' gets a rebooking email", exercise)


def test_sim_3_voicemail_is_retried_and_never_graded(
    shared_database: SharedDatabase,
    llm: LiveLLM,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    async def exercise(sarvam: Sarvam) -> None:
        monkeypatch.setattr(pipeline, "IDLE_SECONDS", SIM_IDLE_SECONDS)
        gates: list[str] = []
        confirm = ScreeningSession.confirm_opening

        def record_gate(session: ScreeningSession, decision: OpeningConfirmation) -> bool:
            passed = confirm(session, decision)
            if passed:
                gates.append(decision.gate)
            return passed

        monkeypatch.setattr(ScreeningSession, "confirm_opening", record_gate)
        booking = await ats_booking(shared_database)
        async with text_call(booking, booking.attempt, llm.key, monkeypatch) as (
            attempt,
            caller,
            running,
        ):
            await caller.hear()
            said = [await caller.say(VOICEMAIL_GREETING, wait_for_speech=False)]
            outcome = await asyncio.wait_for(running, SILENT_CALL_SECONDS)
        said.extend(drain(caller))
        assert caller.session.screening_started_at is None
        # A voicemail greeting is not an answer to the identity question.
        assert gates == [], said
        assert not any("confirming" in line.casefold() for line in said), said
        assert outcome == "timeout", caller.session.end_reason
        await hang_up(booking, attempt, caller.session, outcome)
        state = await booking.state()
        assert state["attempts"] == [("ended", "no_answer"), ("queued", None)]
        assert state["grades"] == []

        retry = await booking.queued_retry()
        assert retry is not None
        await booking.answered(retry)
        response = await detect_machine(booking, retry, accepted, monkeypatch)
        assert response.status_code == 204
        state = await booking.state()
        assert state["attempts"][:2] == [("ended", "no_answer"), ("ended", "voicemail")]
        assert state["attempts"][2:] == [("queued", None)] and state["grades"] == []

    simulate(request, llm, "Voice sim 3: voicemail greeting, then machine detection", exercise)


def test_sim_4_first_not_now_ends_the_call(
    shared_database: SharedDatabase,
    llm: LiveLLM,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    async def exercise(sarvam: Sarvam) -> None:
        monkeypatch.setattr(pipeline, "IDLE_SECONDS", SIM_IDLE_SECONDS)
        for lines in NOT_NOW_OPENINGS:
            booking = await ats_booking(shared_database)
            async with text_call(booking, booking.attempt, llm.key, monkeypatch) as (
                attempt,
                caller,
                running,
            ):
                call = [("agent", await caller.hear())]
                for line in lines:
                    call.append(("candidate", line))
                    reply = await caller.say(line, wait_for_speech=False)
                    call.extend(("agent", text) for text in [reply, *drain(caller)] if text)
                outcome = await asyncio.wait_for(running, SILENT_CALL_SECONDS)
            # Any later prompt would be an idle check, so the first "not now" must end the call.
            assert outcome == "callback_requested", (caller.session.end_reason, call)
            assert caller.session.screening_started_at is None
            await hang_up(booking, attempt, caller.session, outcome)
            assert (await booking.state())["status"] == "awaiting_rebooking"

    simulate(request, llm, "Voice sim 4: the first 'not now' ends the call", exercise)


def test_sim_5_rescheduled_screening_starts_again_and_is_regraded(
    shared_database: SharedDatabase,
    llm: LiveLLM,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    async def exercise(sarvam: Sarvam) -> None:
        booking = await ats_booking(shared_database)
        async with text_call(booking, booking.attempt, llm.key, monkeypatch) as (
            attempt,
            caller,
            running,
        ):
            await converse(caller, READY, sarvam, lambda session: 1 in session.confirmed)
        assert running.result() == "disconnected"
        await hang_up(booking, attempt, caller.session, "disconnected")
        attempts = booking.attempts()
        while retry := await booking.queued_retry():
            unanswered = await attempts.get(retry)
            assert unanswered and await attempts.reserve(unanswered)
            await attempts.finish(unanswered, "no_answer")
        state = await booking.state()
        assert state["attempts"][0] == ("ended", "disconnected") and len(state["attempts"]) == 4
        assert state["status"] == "needs_recruiter"
        await grade_with_sarvam(booking, sarvam, {1})

        resumed = await resume_with_new_booking(booking)
        await screen_to_the_end(booking, resumed, sarvam, llm.key, monkeypatch)
        await grade_with_sarvam(booking, sarvam, {1, 2})
        assert (await booking.state())["grading_revision"] == 2

    simulate(
        request,
        llm,
        "Voice sim 5: dropped call rescheduled by HR, starts again, regraded",
        exercise,
    )


def test_sim_6_grader_failure_is_held_for_review_not_scored_zero(
    shared_database: SharedDatabase,
    llm: LiveLLM,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    async def exercise(sarvam: Sarvam) -> None:
        booking = await ats_booking(shared_database)
        await screen_to_the_end(booking, booking.attempt, sarvam, llm.key, monkeypatch)
        repairs: list[int] = []

        class FaultyGrader:
            """The batch reply is invalid JSON and question 2 never comes back."""

            async def propose(self, model: str, prompt: str, data: Any, **options: Any) -> Any:
                if len(data["answers"]) > 1:
                    ProposedGrades.model_validate_json("{")
                position = data["answers"][0]["question"]["position"]
                repairs.append(position)
                if position == 2:
                    return ProposedGrades(grades=[]), {}
                return await sarvam.propose(model, prompt, data, **options)

        items = await grade_with_sarvam(booking, sarvam, {1, 2}, FaultyGrader())
        assert sorted(repairs).count(2) == 2, repairs
        [screening] = await booking.rows(
            "SELECT grading_status,overall_score FROM screenings WHERE id=%s", booking.screening
        )
        technical, general = items
        assert general["answer_status"] == "needs_review" and general["score"] is None
        assert screening["grading_status"] == "needs_review"
        # The unassessed answer is not averaged in as zero.
        assert screening["overall_score"] == technical["score"], (screening, items)

    simulate(request, llm, "Voice sim 6: grader failure held for review, not 0", exercise)
