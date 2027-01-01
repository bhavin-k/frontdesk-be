"""Verify the code-owned screening gates and transcript evidence."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from openai.types.chat import ChatCompletion
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import (
    InterimTranscriptionFrame,
    TranscriptionFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.transcriptions.language import Language

from voice_agent.adapters.pipecat_services import build_rp, build_stt, build_tts
from voice_agent.adapters.sarvam_live import SarvamScreeningLLMService
from voice_agent.adapters.screenings import QuestionGrade, Screenings
from voice_agent.core.config import OPENING_ALLOWANCE_SECONDS, RP_MODEL
from voice_agent.modules.screening import session as screening_session
from voice_agent.modules.screening import timing
from voice_agent.modules.screening.closing import flows_goodbye
from voice_agent.modules.screening.contracts import (
    AnswerEvidence,
    Attempt,
    CloseReason,
    ConfirmedAnswer,
    FollowUp,
    FrozenConfig,
    FrozenScreening,
    GradeProposal,
    Job,
    OpeningConfirmation,
    ProposedGrades,
    Question,
    QuestionProgress,
    QuestionResolution,
    RubricCriterion,
    TranscriptTurn,
)
from voice_agent.modules.screening.grading import (
    INVALID_OUTPUT_FEEDBACK,
    REPAIR_INSTRUCTIONS,
    grade,
    validate_grades,
)
from voice_agent.modules.screening.scoring import ScreeningScores, calculate_scores
from voice_agent.modules.screening.session import Phase, SaveFailure, ScreeningSession
from voice_agent.modules.screening.timing import ScreeningClock
from voice_agent.modules.screening_flows.frames import has_speech
from voice_agent.prompts.loader import versions


class MemoryAnswers:
    """Record the writes requested by the session."""

    def __init__(self) -> None:
        self.saved: list[QuestionProgress] = []
        self.turns: list[TranscriptTurn] = []
        self.lookups: list[list[int]] = []

    async def save_progress(
        self, _attempt: Attempt, progress: QuestionProgress, *, previous: QuestionProgress | None
    ) -> bool:
        saved = next(
            (item for item in reversed(self.saved) if item.position == progress.position), None
        )
        if saved != previous:
            return False
        self.saved.append(progress)
        return True

    async def transcript(self, _attempt: Attempt, turn: TranscriptTurn) -> None:
        self.turns.append(turn)

    async def answer_turns(self, _attempt: Attempt, sequences: list[int]) -> list[AnswerEvidence]:
        self.lookups.append(sequences)
        return [
            AnswerEvidence(turn=turn.sequence_no, text=turn.turn_text)
            for turn in self.turns
            if turn.sequence_no in sequences and turn.speaker == "candidate"
        ]


@pytest.fixture
def interview() -> ScreeningSession:
    """Return a small fictional interview without calling a provider."""
    question = Question(
        position=1,
        prompt_text="Are you available in Mumbai?",
        category="general",
        answer_type="yes_no",
        rubric=[RubricCriterion(description="Answer clearly.", points=100)],
    )
    attempt = Attempt(
        id=uuid4(),
        screening_id=uuid4(),
        tenant_id=uuid4(),
        booking_id=uuid4(),
        status="active",
        to_phone_e164="+910000000000",
    )
    config = FrozenConfig(
        candidate_name="Asha Test",
        company="Test Company",
        role_title="Engineer",
        jd_summary="Build APIs",
        resume_summary="Improved APIs",
        company_facts=[],
        recruiter_instructions="",
        voice="shubh_enhi_ads",
        duration_seconds=1800,
        prompt_versions={},
        models={},
    )
    return ScreeningSession(
        attempt,
        FrozenScreening(config=config, language="en-IN", questions=[question]),
        MemoryAnswers(),
    )


async def test_reconnect_consent_matches_the_prompt_that_was_spoken(
    interview: ScreeningSession,
) -> None:
    interview.phase = Phase.WILLINGNESS
    interview.resume_deadline = datetime.now(UTC) + timedelta(minutes=6, seconds=5)
    spoken = interview.consent_prompt()
    # The minute rolls over while the prompt is still playing.
    interview.resume_deadline -= timedelta(seconds=10)
    assert interview.consent_prompt() != spoken
    await interview.record("agent", spoken)
    interview.candidate_turn()
    assert interview.opening_prompt_delivered
    assert interview.confirm_opening(OpeningConfirmation(gate="willingness"))


def test_reconnect_announces_current_budget(interview: ScreeningSession) -> None:
    interview.resume_deadline = datetime.now(UTC) + timedelta(minutes=6, seconds=42)
    assert interview.consent_prompt().startswith(
        "Our last call was interrupted. We hadn't finished the first question, "
        "and we have about 6 minutes left."
    )
    assert "seconds" not in interview.consent_prompt()
    interview.resume_deadline -= timedelta(minutes=2)
    assert "about 4 minutes left" in interview.consent_prompt()
    interview.resume_deadline = datetime.now(UTC) + timedelta(seconds=40)
    assert "less than a minute left" in interview.consent_prompt()


def test_existing_booking_with_long_summaries(interview: ScreeningSession) -> None:
    data = interview.snapshot.model_dump()
    for field in ("jd_summary", "resume_summary"):
        data["config"][field] = "x" * 4650
    config = FrozenScreening.model_validate(data).config
    assert config.jd_summary == config.resume_summary == "x" * 4000


@pytest.mark.parametrize(("duration", "remind_at", "minutes"), [(300, 120, 2), (600, 300, 5)])
def test_time_notice_waits_for_screening_and_plays_once(
    interview: ScreeningSession,
    monkeypatch: pytest.MonkeyPatch,
    duration: int,
    remind_at: int,
    minutes: int,
) -> None:
    now = 0
    monkeypatch.setattr(timing, "monotonic", lambda: now)
    interview.snapshot.config.duration_seconds = duration
    clock = ScreeningClock(interview)
    reply = "Let's go to the next question."
    opening_elapsed = 48
    now = opening_elapsed
    assert clock.remaining() == OPENING_ALLOWANCE_SECONDS - opening_elapsed
    assert clock.announce(reply) == reply
    interview.phase = Phase.SCREENING
    clock.start()
    assert clock.remaining() == duration
    now = opening_elapsed + duration - remind_at - 1
    assert clock.announce(reply) == reply
    now += 2
    interview.caller_speaking = True
    assert clock.announce(reply) == reply
    interview.caller_speaking = False
    assert clock.announce(reply) == f"We have about {minutes} minutes left. {reply}"
    assert clock.announce(reply) == reply


def test_flows_clock_gives_full_interview_budget_after_a_long_opening(
    interview: ScreeningSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0
    monkeypatch.setattr(timing, "monotonic", lambda: now)
    interview.snapshot.config.duration_seconds = 600
    total = 1800
    clock = ScreeningClock(interview, total_call_seconds=total)

    now = OPENING_ALLOWANCE_SECONDS + 30
    assert clock.remaining() == total - now
    clock.start()
    assert clock.remaining() == 600

    now = total - 10
    clock.start()
    assert clock.remaining() == 10
    assert clock.final_answer_deadline(20) == total


async def test_gates_and_question_progress(interview: ScreeningSession) -> None:
    first = QuestionResolution(position=1, status="answered")
    assert await interview.resolve(first) is SaveFailure.NOT_SCREENING
    assert not interview.confirm_opening(OpeningConfirmation(gate="identity"))
    assert interview.phase is Phase.IDENTITY
    await interview.record("agent", interview.greeting(), interrupted=True)
    interview.candidate_turn()
    assert not interview.confirm_opening(OpeningConfirmation(gate="identity"))
    await interview.record("agent", interview.greeting())
    interview.candidate_turn()
    assert interview.confirm_opening(OpeningConfirmation(gate="identity"))
    assert not interview.confirm_opening(OpeningConfirmation(gate="willingness"))
    await interview.record("agent", interview.consent_prompt(), interrupted=True)
    interview.candidate_turn()
    assert not interview.confirm_opening(OpeningConfirmation(gate="willingness"))
    await interview.record("agent", interview.opening_prompt(explain_format=True))
    interview.candidate_turn()
    assert interview.confirm_opening(OpeningConfirmation(gate="willingness"))
    assert not interview.request_close(CloseReason.FINISHED)
    assert await interview.resolve(first) is SaveFailure.TURN_ALREADY_HANDLED
    interview.candidate_turn()
    assert (
        await interview.resolve(QuestionResolution(position=2, status="answered"))
        is SaveFailure.STALE_QUESTION
    )
    assert await interview.resolve(first) is SaveFailure.QUESTION_NOT_PRESENTED
    assert interview.question
    await interview.record("agent", interview.question.prompt_text)
    interview.candidate_turn()
    await interview.record("candidate", "Mumbai works for me.")
    assert await interview.resolve(first) is None
    assert await interview.resolve(first) is SaveFailure.STALE_QUESTION
    assert interview.request_close(CloseReason.FINISHED)


async def test_punctuation_only_transcriptions_do_not_reach_the_model() -> None:
    timestamp = datetime.now(UTC).isoformat()
    assert not await has_speech(TranscriptionFrame("। .", "caller", timestamp))
    assert not await has_speech(InterimTranscriptionFrame("...", "caller", timestamp))
    assert await has_speech(TranscriptionFrame("हाँ।", "caller", timestamp))
    assert await has_speech(TranscriptionFrame("Yes.", "caller", timestamp))


async def test_talked_over_follow_up_is_not_spent(interview: ScreeningSession) -> None:
    interview.phase = Phase.SCREENING
    assert interview.question
    interview.question.allow_follow_up = True
    await interview.record("agent", interview.question.prompt_text)
    interview.candidate_turn()
    follow_up = FollowUp(position=1, prompt="Which alerts did you set?")
    assert interview.request_follow_up(follow_up)
    await interview.record("agent", follow_up.prompt, interrupted=True)
    interview.candidate_turn()
    assert interview.unheard_follow_up == follow_up.prompt
    assert not interview.replying_to_follow_up
    assert interview.remaining_follow_ups(1) == 2

    assert interview.request_follow_up(follow_up)
    await interview.record("agent", f"Sure. {follow_up.prompt}")
    interview.candidate_turn()
    assert interview.unheard_follow_up is None and interview.replying_to_follow_up
    assert interview.remaining_follow_ups(1) == 1


async def test_acknowledgement_keeps_the_answer_open(
    interview: ScreeningSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr(screening_session, "monotonic", lambda: now)
    interview.phase = Phase.SCREENING
    assert interview.question
    await interview.record("agent", interview.question.prompt_text)
    interview.candidate_turn()
    await interview.record("candidate", "Mumbai is fine.")
    assert interview.invite_additions("Sure. Anything else?")
    now = 5.0
    assert not interview.answer_pause_elapsed()
    await interview.record("agent", "Sure. Anything else?")
    interview.caller_speaking = True
    now = 8.0
    assert not interview.answer_pause_elapsed()

    interview.candidate_turn()
    await interview.record("candidate", "I can commute three days a week.")
    assert interview.invite_additions("Understood. Would you add anything to that?")
    await interview.record("agent", "Understood. Would you add anything to that?")
    now = 11.0
    assert interview.answer_pause_elapsed()
    decision = QuestionResolution(position=1, status="answered")
    assert await interview.resolve(decision, after_pause=True) is None
    assert cast(MemoryAnswers, interview.store).saved[0].evidence_turns == [2, 4]


def test_post_call_extracts_typed_answer_from_candidate_evidence(
    interview: ScreeningSession,
) -> None:
    attempt_id = interview.attempt.id
    question = interview.snapshot.questions[0]
    answer = ConfirmedAnswer(
        question=question, value=None, attempt_id=attempt_id, evidence_turn=1, evidence_turns=[1]
    )
    evidence = {
        attempt_id: [
            TranscriptTurn(
                sequence_no=1,
                speaker="candidate",
                spoken_at=datetime.now(UTC),
                turn_text="Mumbai works for me.",
            )
        ]
    }
    proposal = GradeProposal(
        position=1,
        status="answered",
        awards=[100],
        reason="Confirmed availability.",
        evidence_turns=[1],
        answer_value=True,
        answer_date=None,
    )
    assert (
        validate_grades([answer], evidence, ProposedGrades(grades=[proposal]))[0].answer_value
        is True
    )
    proposal.answer_value = "maybe"
    other = answer.model_copy(update={"question": question.model_copy(update={"position": 2})})
    good = proposal.model_copy(update={"position": 2, "answer_value": True})
    grades = validate_grades([answer, other], evidence, ProposedGrades(grades=[proposal, good]))
    assert grades[0].score is None
    assert grades[0].answer_value is None
    assert "valid yes_no answer" in grades[0].reason
    assert grades[1].score == 100


def test_text_grade_uses_cited_transcript_when_extraction_is_missing(
    interview: ScreeningSession,
) -> None:
    question = interview.snapshot.questions[0].model_copy(update={"answer_type": "text"})
    attempt = interview.attempt.id
    answer = ConfirmedAnswer(
        question=question, value=None, attempt_id=attempt, evidence_turn=2, evidence_turns=[2]
    )
    turn = TranscriptTurn(
        sequence_no=2,
        speaker="candidate",
        spoken_at=datetime.now(UTC),
        turn_text="I used a durable queue and an idempotency key.",
    )
    proposal = GradeProposal(
        position=1,
        status="answered",
        awards=[90],
        reason="Concrete approach.",
        evidence_turns=[2],
        answer_value=None,
        answer_date=None,
    )
    grades = validate_grades([answer], {attempt: [turn]}, ProposedGrades(grades=[proposal]))
    assert grades[0].score == 90
    assert grades[0].answer_value == turn.turn_text
    proposal.reason = "..."
    placeholder = validate_grades([answer], {attempt: [turn]}, ProposedGrades(grades=[proposal]))
    assert placeholder[0].score is None
    assert placeholder[0].validation_failed
    proposal.reason = "Concrete approach."
    proposal.evidence_turns = [3]
    invalid = validate_grades([answer], {attempt: [turn]}, ProposedGrades(grades=[proposal]))
    assert invalid[0].score is None
    assert invalid[0].validation_failed


@pytest.mark.parametrize(
    ("reason", "language", "expected"),
    [
        (
            CloseReason.DECLINED,
            "en-IN",
            "No problem. We respect your decision. Thank you for your time, goodbye.",
        ),
        (
            CloseReason.WRONG_PERSON,
            "en-IN",
            "Oh, I think I've reached the wrong person. Thank you for your time, goodbye.",
        ),
        (
            CloseReason.DECLINED,
            "hi-IN",
            "कोई बात नहीं। हम आपके फ़ैसले का सम्मान करते हैं। आपके समय के लिए धन्यवाद, नमस्ते।",
        ),
        (
            CloseReason.WRONG_PERSON,
            "hi-IN",
            "ओह, लगता है मैं किसी और से बात कर रहा हूँ। आपके समय के लिए धन्यवाद, नमस्ते।",
        ),
    ],
)
def test_opening_goodbye_acknowledges_the_close_reason(
    interview: ScreeningSession,
    reason: CloseReason,
    language: Literal["en-IN", "hi-IN"],
    expected: str,
) -> None:
    interview.language = language
    interview.candidate_turn()

    assert interview.request_close(reason)
    assert not interview.request_close(CloseReason.RECRUITER)
    assert interview.goodbye() == expected


@pytest.mark.parametrize(
    ("voice", "spoken", "other"),
    [
        ("shubh_enhi_companion", "रहा हूँ", "रही हूँ"),
        ("ishita_enhi_customer", "रही हूँ", "रहा हूँ"),
        ("kalpit_enhi_customer", "रही हूँ", "रहा हूँ"),
    ],
)
def test_hindi_lines_match_the_gender_of_the_voice(
    interview: ScreeningSession, voice: str, spoken: str, other: str
) -> None:
    config = interview.snapshot.config.model_copy(update={"voice": voice})
    interview.snapshot = interview.snapshot.model_copy(update={"config": config})
    interview.language = "hi-IN"
    interview.resume_deadline = datetime.now(UTC) + timedelta(minutes=5)
    lines = [interview.greeting()]
    for reason in CloseReason:
        interview.end_reason = reason
        lines += [interview.goodbye(), flows_goodbye(interview, None)]

    assert sum(spoken in line for line in lines) >= 9
    assert not any(other in line or "{" in line for line in lines)


async def test_recruiter_confirmation_requires_a_fully_spoken_prompt(
    interview: ScreeningSession,
) -> None:
    interview.phase = Phase.SCREENING
    interview.candidate_turn()
    prompt = interview.recruiter_confirmation_prompt()

    await interview.record("agent", prompt, interrupted=True)
    interview.candidate_turn()
    assert not interview.recruiter_confirmation_pending

    await interview.record("agent", prompt)
    interview.candidate_turn()
    assert interview.recruiter_confirmation_pending
    interview.candidate_turn()
    assert not interview.recruiter_confirmation_pending


def test_pipeline_adapters_use_each_selected_provider(interview: ScreeningSession) -> None:
    config = interview.snapshot.config
    config.rp_provider = "openai"
    config.stt_provider = "cartesia"
    config.models = {"rp": "gpt-6-luna", "stt": "ink-2", "tts": "bulbul:v4-flash"}
    assert (
        type(build_rp(config, "test-openai-key", "screening")).__name__
        == "OpenAIResponsesHttpLLMService"
    )
    assert (
        type(build_stt(config, "test-cartesia-key", Language.EN_IN)).__name__
        == "CartesiaSTTService"
    )
    assert type(build_tts(config, "test-sarvam-key", Language.EN_IN)).__name__ == "SarvamTTSService"


async def test_followup_limit_and_skip(interview: ScreeningSession) -> None:
    interview.snapshot.questions[0].allow_follow_up = True
    for gate in ("identity", "willingness"):
        await interview.record("agent", interview.opening_prompt())
        interview.candidate_turn()
        assert interview.confirm_opening(OpeningConfirmation(gate=gate))
    assert interview.question
    await interview.record("agent", interview.question.prompt_text)
    follow_up = FollowUp(position=1, prompt="Could you give an example?")
    interview.candidate_turn()
    assert interview.request_follow_up(follow_up)
    assert not interview.request_follow_up(follow_up)
    assert (
        await interview.resolve(QuestionResolution(position=1, status="insufficient"))
        is SaveFailure.TURN_ALREADY_HANDLED
    )
    await interview.record("agent", follow_up.prompt)
    interview.candidate_turn()
    assert not interview.request_follow_up(follow_up)
    assert interview.request_follow_up(
        FollowUp(position=1, prompt="When could you start working there?")
    )
    interview.candidate_turn()
    assert not interview.request_follow_up(follow_up)
    assert await interview.resolve(QuestionResolution(position=1, status="skipped")) is None
    assert interview.request_close(CloseReason.FINISHED)
    assert interview.goodbye().startswith(interview.skip_notice())
    assert interview.progress()["resolved_count"] == 1
    assert interview.progress()["confirmed_count"] == 0


async def test_reopened_attempt_can_check_a_confirmed_question(interview: ScreeningSession) -> None:
    assert interview.question
    interview.phase = Phase.SCREENING
    await interview.record("agent", interview.question.prompt_text)
    interview.candidate_turn()
    await interview.record("candidate", "Mumbai works for me.")
    assert await interview.resolve(QuestionResolution(position=1, status="answered")) is None
    store = cast(MemoryAnswers, interview.store)
    reopened = ScreeningSession(
        interview.attempt, interview.snapshot, store, saved_progress=store.saved
    )
    reopened.phase = Phase.SCREENING
    reopened.candidate_turn()

    result = await reopened.review_answer(1)

    assert reopened.progress()["confirmed_count"] == 1
    assert result == {
        "position": 1,
        "status": "answered",
        "candidate_evidence": [{"turn": 2, "text": "Mumbai works for me."}],
    }
    assert await reopened.review_answer(1) is None
    reopened.candidate_turn()
    assert await reopened.review_answer(2) is None
    assert store.lookups == [[2]]


def test_grading_validates_score_and_exact_turn(interview: ScreeningSession) -> None:
    attempt_id = interview.attempt.id
    question = interview.snapshot.questions[0]
    answer = ConfirmedAnswer(question=question, value=True, attempt_id=attempt_id, evidence_turn=3)
    turns = {
        attempt_id: [
            TranscriptTurn(
                sequence_no=number, speaker=speaker, spoken_at=datetime.now(UTC), turn_text=text
            )
            for number, speaker, text in [
                (1, "candidate", "Speaking"),
                (2, "agent", question.prompt_text),
                (3, "candidate", "I am available."),
            ]
        ]
    }
    proposal = GradeProposal(
        position=1,
        status="answered",
        awards=[85],
        reason="Clear answer.",
        evidence_turns=[3],
        answer_value=None,
        answer_date=None,
    )
    scored = validate_grades([answer], turns, ProposedGrades(grades=[proposal]))
    assert scored[0].score == 85
    proposal.evidence_turns = [1]
    [cited] = validate_grades([answer], turns, ProposedGrades(grades=[proposal]))
    assert cited.validation_failed and "Grader cited" in cited.reason
    # A regraded answer keeps its earlier value while it waits for review.
    assert cited.status == "needs_review" and cited.answer_value is True
    proposal.evidence_turns, proposal.awards = [3], [101]
    [ranged] = validate_grades([answer], turns, ProposedGrades(grades=[proposal]))
    assert ranged.validation_failed and "out-of-range" in ranged.reason


def test_screening_score_counts_unanswered_questions() -> None:
    items = [("technical", Decimal(90), False), *[("technical", None, False)] * 4]
    assert calculate_scores(items) == ScreeningScores(
        overall=Decimal("18.00"),
        technical=Decimal("18.00"),
        general=None,
        scored_answer_average=Decimal("90.00"),
    )
    assert calculate_scores([*items, ("general", Decimal(60), False)]) == ScreeningScores(
        overall=Decimal("25.00"),
        technical=Decimal("18.00"),
        general=Decimal("60.00"),
        scored_answer_average=Decimal("75.00"),
    )
    assert calculate_scores([("technical", None, False)]) == ScreeningScores(
        overall=Decimal("0.00"),
        technical=Decimal("0.00"),
        general=None,
        scored_answer_average=None,
    )


def test_answers_awaiting_review_are_left_out_of_the_score() -> None:
    items = [
        ("technical", Decimal(80), False),
        ("technical", None, True),
        ("general", Decimal(60), False),
        ("general", None, False),
    ]
    assert calculate_scores(items) == ScreeningScores(
        overall=Decimal("46.67"),
        technical=Decimal("80.00"),
        general=Decimal("30.00"),
        scored_answer_average=Decimal("70.00"),
    )
    # Too few assessed answers leave no overall score rather than a misleading one.
    mostly_unassessed = [("technical", Decimal(90), False), *[("technical", None, True)] * 2]
    assert calculate_scores(mostly_unassessed) == ScreeningScores(
        overall=None, technical=None, general=None, scored_answer_average=Decimal("90.00")
    )


class GradingStore:
    """Serve one screening's evidence to `grade` and keep what it publishes."""

    def __init__(self, snapshot: FrozenScreening, answers: list[ConfirmedAnswer], turns: dict):
        self.frozen, self.answers, self.turns = snapshot, answers, turns
        self.published: dict[str, object] = {}

    async def snapshot(self, *_ids: object) -> FrozenScreening:
        return self.frozen

    async def evidence(self, *_ids: object) -> tuple[object, ...]:
        return list(self.answers), self.turns, [], {}

    async def publish_grades(self, *args: object) -> None:
        self.published = {"grades": args[2], "aggregates": args[3], "trace": args[6]}


async def test_grader_failures_are_repaired_then_held_for_review(
    interview: ScreeningSession,
) -> None:
    general = interview.snapshot.questions[0]
    technical = general.model_copy(
        update={"position": 2, "category": "technical", "answer_type": "text"}
    )
    snapshot = interview.snapshot.model_copy(
        update={
            "questions": [general, technical],
            "config": interview.snapshot.config.model_copy(
                update={"prompt_versions": versions(), "models": {"grader": "test-grader"}}
            ),
        }
    )
    attempt_id = interview.attempt.id
    spoken = datetime.now(UTC)
    turns = {
        attempt_id: [
            TranscriptTurn(sequence_no=2, speaker="candidate", spoken_at=spoken, turn_text="Yes."),
            TranscriptTurn(
                sequence_no=4, speaker="candidate", spoken_at=spoken, turn_text="I add an index."
            ),
        ]
    }
    answers = [
        ConfirmedAnswer(
            question=question,
            value=None,
            attempt_id=attempt_id,
            evidence_turn=turn,
            evidence_turns=[turn],
        )
        for question, turn in ((general, 2), (technical, 4))
    ]
    calls: list[tuple[int | None, str, object]] = []

    class Grader:
        async def propose(self, _model: str, prompt: str, data: dict, **_: object) -> tuple:
            batch = data["answers"]
            position = batch[0]["question"]["position"] if len(batch) == 1 else None
            calls.append((position, prompt, data.get("validation_feedback")))
            if position is None or (position == 2 and len(calls) < 4):
                # The whole batch, then the first repair of question 2, is unusable JSON.
                ProposedGrades.model_validate_json("not json")
            if position == 2:
                return ProposedGrades(grades=[]), {}
            return ProposedGrades(
                grades=[
                    GradeProposal(
                        position=1,
                        status="answered",
                        awards=[80],
                        reason="Clear yes.",
                        evidence_turns=[2],
                        answer_value=True,
                        answer_date=None,
                    )
                ]
            ), {}

    store = GradingStore(snapshot, answers, turns)
    job = Job(
        id=uuid4(),
        lease_token=uuid4(),
        tenant_id=interview.attempt.tenant_id,
        job_type="grade_screening",
        payload={},
        attempt_count=1,
        max_attempts=3,
    )

    async def select(_provider: str) -> Grader:
        return Grader()

    await grade(cast(Screenings, store), job, interview.attempt.screening_id, select)

    assert sorted(position or 0 for position, _, _ in calls) == [0, 1, 2, 2]
    assert all(prompt.endswith(REPAIR_INSTRUCTIONS) for position, prompt, _ in calls if position)
    assert [feedback for position, _, feedback in calls if position == 2] == [
        "Grader did not return one result for this question.",
        INVALID_OUTPUT_FEEDBACK,
    ]
    grades = cast(list[QuestionGrade], store.published["grades"])
    assert [(item.position, item.score, item.status) for item in grades] == [
        (1, Decimal("80.00"), "answered"),
        (2, None, "needs_review"),
    ]
    # The unassessed answer is not counted as zero; with half assessed the score stands.
    assert store.published["aggregates"] == (Decimal("80.00"), None, Decimal("80.00"))
    trace = cast(dict, store.published["trace"])
    assert trace["error_type"] == "ValidationError"
    assert trace["missing_questions_retry"]["positions"] == [1, 2]
    assert trace["missing_questions_retry"]["questions"]["2"] == [
        {"error_type": "ValidationError"},
        {},
    ]


def test_grading_credits_followups_and_interrupted_continuation(
    interview: ScreeningSession,
) -> None:
    attempt = interview.attempt.id
    question = interview.snapshot.questions[0]
    answer = ConfirmedAnswer(question=question, value=True, attempt_id=attempt, evidence_turn=4)
    turns = [
        TranscriptTurn(
            sequence_no=i,
            speaker=speaker,
            turn_text=speech,
            spoken_at=datetime.now(UTC),
            interrupted=interrupted,
        )
        for i, speaker, speech, interrupted in [
            (1, "agent", question.prompt_text, False),
            (2, "candidate", "I used to work there.", False),
            (3, "agent", "Could you elaborate?", False),
            (4, "candidate", "I am available.", False),
            (5, "agent", "Next question", True),
            (6, "candidate", "I can start remotely first.", False),
            (7, "agent", "A different question", False),
        ]
    ]
    proposed = ProposedGrades(
        grades=[
            GradeProposal(
                position=1,
                status="answered",
                awards=[90],
                reason="Availability explained.",
                evidence_turns=[2, 4, 6],
                answer_value=None,
                answer_date=None,
            )
        ]
    )
    assert validate_grades([answer], {attempt: turns}, proposed)[0].score == 90


@pytest.mark.parametrize("arguments", ['{"position": 1, "status": "answered"}', '": 1}'])
async def test_sarvam_dispatches_complete_screening_tools(
    monkeypatch: pytest.MonkeyPatch, arguments: str
) -> None:
    model = SarvamScreeningLLMService(
        api_key="test-key",
        settings=SarvamScreeningLLMService.Settings(
            model=RP_MODEL, system_instruction="Use an approved screening action."
        ),
    )
    completion = ChatCompletion.model_validate(
        {
            "id": "test-response",
            "created": 0,
            "model": RP_MODEL,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "test-tool",
                                "type": "function",
                                "function": {"name": "resolve_answer", "arguments": arguments},
                            }
                        ],
                    },
                }
            ],
        }
    )
    create = AsyncMock(return_value=completion)
    dispatch = AsyncMock()
    monkeypatch.setattr(model._client.chat.completions, "create", create)
    monkeypatch.setattr(model, "run_function_calls", dispatch)
    context = LLMContext(
        messages=[{"role": "user", "content": "I can answer."}],
        tools=ToolsSchema(
            standard_tools=[
                FunctionSchema(
                    name="resolve_answer",
                    description="Record the current answer disposition.",
                    properties={"position": {"type": "integer"}, "status": {"type": "string"}},
                    required=["position", "status"],
                )
            ]
        ),
        tool_choice="required",
    )
    await model._process_context(context)
    assert create.call_args.kwargs["stream"] is False
    assert "stream_options" not in create.call_args.kwargs
    if arguments.startswith("{"):
        call = dispatch.call_args.args[0][0]
        assert call.arguments == {"position": 1, "status": "answered"}
        assert call.tool_call_id == "test-tool"
    else:
        dispatch.assert_not_awaited()
    await model._client.close()
