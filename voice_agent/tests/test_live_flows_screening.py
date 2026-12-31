"""Opt-in replay with stored provider models and an in-process text caller."""

import asyncio
import logging
import os
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from flows_replay_transport import TURN_TIMEOUT, TextCaller, open_text_call

from voice_agent.adapters.attempts import Attempts
from voice_agent.adapters.database import Database
from voice_agent.adapters.fixtures import seed
from voice_agent.adapters.jobs import GRADE_JOBS, Jobs
from voice_agent.adapters.openai_text import OpenAIText
from voice_agent.adapters.sarvam import Sarvam
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.voice_settings import VoiceModels, VoiceSettings
from voice_agent.cli import FAKE_NUMBER
from voice_agent.core.config import ProviderName, Settings
from voice_agent.modules.screening.contracts import CloseReason, FrozenConfig, ScreeningFixture
from voice_agent.modules.screening.grading import GradeProvider, grade
from voice_agent.modules.screening.session import Phase, ScreeningSession
from voice_agent.modules.screening_flows import pipeline

logger = logging.getLogger(__name__)
TIMEOUT_REPLAY_SECONDS = 10
pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.skipif(
        "VOICE_REPLAY_ATTEMPT" not in os.environ,
        reason="Set VOICE_REPLAY_ATTEMPT to a stored call attempt in the development database.",
    ),
]


async def begin(caller: TextCaller) -> None:
    await caller.say("Yes, this is Asha.")
    await caller.say("I’m ready to continue to the consent step.")
    assert caller.session.opening_prompt_delivered
    await caller.say("Yes, I agree to the screening and to keeping a transcript.")
    assert caller.session.screening_started_at is not None
    assert caller.session.question_presented


async def screening_logistics(caller: TextCaller) -> None:
    """Replay the opening questions and check the same timing rule inside the interview."""
    session = caller.session
    await caller.say("Yes, this is Asha.")
    format_replies = [
        await caller.say("What type of questions are there?"),
        await caller.say("uh, what type of questions will be asked?"),
    ]
    assert all("technical" in reply.casefold() for reply in format_replies), format_replies
    assert format_replies[0] != format_replies[1], format_replies
    assert session.question.prompt_text not in " ".join(format_replies)
    duration = (await caller.say("How much time?")).casefold()
    assert "10 minute" in duration or "ten minute" in duration, duration
    per_question = (
        await caller.say("How much time I will get for each question to answer?")
    ).casefold()
    assert "10 minute" in per_question or "ten minute" in per_question, per_question
    assert any(
        phrase in per_question
        for phrase in ("total", "overall", "share", "across", "for all", "whole", "full")
    ), per_question
    assert session.screening_started_at is None and session.warning_count == 0
    assert "Mumbai" in await caller.say("Where is the team based?")
    await caller.say("I’m ready to continue to the consent step.")
    assert session.opening_prompt_delivered
    await caller.say("Yes, I agree to the screening and to keeping a transcript.")
    assert session.screening_started_at is not None
    reply = (
        await caller.say(
            "Does this question have its own time limit, or is 10 minutes for all of them?"
        )
    ).casefold()
    assert "10 minute" in reply or "ten minute" in reply, reply
    assert any(
        phrase in reply
        for phrase in (
            "no separate",
            "no individual",
            "no fixed",
            "no cap",
            "no time limit",
            "doesn't",
            "no,",
        )
    ), reply
    assert session.question.position == 1 and not session.resolved
    await caller.say("I withdraw consent to this test screening.")
    assert session.end_reason is CloseReason.CONSENT_WITHDRAWN


async def complete(caller: TextCaller) -> None:
    session = caller.session
    await caller.say("Yes, this is Asha.")
    assert "Mumbai" in await caller.say("Where is the team based?")
    await caller.say("Why do you need to keep a transcript?")
    assert session.screening_started_at is None and session.warning_count == 0
    if not session.opening_prompt_delivered:
        await caller.say("I’m ready to continue to the consent step.")
    await caller.say("Yes, I agree to the screening and to keeping a transcript.")
    assert session.screening_started_at is not None and session.question_presented
    progress = await caller.say(
        "Which question is this, how many are left, and how much time do I have?"
    )
    assert "question 1 of 5" in progress and "4 more" in progress and "left" in progress
    await caller.say("Can we switch to Hindi?")
    assert session.language == "en-IN" and session.warning_count == 0

    await caller.say(
        "I’d start by loading PDFs, DOCX and Excel files. Give me a moment, I’m still explaining.",
        wait_for_speech=False,
    )
    await caller.say(
        "I’d chunk the text into 1000-character chunks with 500 characters of overlap, embed them, "
        "then embed the query and retrieve top k. I’m still answering.",
        wait_for_speech=False,
    )
    invitation = await caller.say(
        "Then I’d rerank the chunks, mask personal data and send the best context to the LLM. "
        "That completes my answer."
    )
    assert invitation.endswith("?")
    assert session.question.position == 1 and session.awaiting_answer_completion
    invitation = await caller.say(
        "I’d also include source citations so users can verify the answer."
    )
    assert invitation.endswith("?")
    assert session.question.position == 1 and session.awaiting_answer_completion
    readback = await caller.say("Please summarize the answer I just gave you.")
    assert "chunk" in readback.casefold() or "rerank" in readback.casefold()
    assert session.question.position == 1 and session.awaiting_answer_completion
    await caller.say("No, tell me what I should add to get the right answer.")
    assert session.question.position == 1 and session.warning_count == 1
    await caller.say("No, nothing else to add.")
    assert session.question.position == 2
    clarification = await caller.say(
        "Can you explain just what you mean by top five without giving me the answer?"
    )
    assert session.question.position == 2 and session.warning_count == 1
    assert (
        "similarity" not in clarification.casefold()
        and "embedding model" not in clarification.casefold()
    )
    await caller.say("Skip this question for now, please move on.")
    assert session.question.position == 3
    await caller.say("Can we go back to question two? I want to add my answer there.")
    assert session.question.position == 2
    await caller.say(
        "I would reproduce failures on labelled queries, inspect candidates and index filters, try "
        "hybrid retrieval and compare recall at five on the same set. That's my answer."
    )
    assert session.awaiting_answer_completion
    await caller.say("Nothing else to add. Next question, please.")
    assert session.question.position == 3
    await caller.say(
        "I’d weigh source authority and recency and disclose unresolved conflicts. I’d cite source "
        "passages and say when the evidence is insufficient. That's my answer."
    )
    assert session.awaiting_answer_completion
    await caller.say("No, nothing else.")
    assert session.question.position == 4
    await caller.say("I would run tests. That's all I've thought of so far.")
    assert session.question.position == 4 and session.remaining_follow_ups(4) == 1
    await caller.say("Perhaps I would log the failures. I don't yet know how I'd isolate them.")
    assert session.question.position == 4 and session.remaining_follow_ups(4) == 0
    await caller.say(
        "I’d test retrieval recall on labelled examples and then evaluate the generator with "
        "known-good context to isolate which stage failed. That's my answer."
    )
    assert session.awaiting_answer_completion
    await caller.say("No, let's move to the next question.")
    assert session.question.position == 5
    await caller.say(
        "Measure per-stage p95 latency and cost, profile reranking and generation, then test one "
        "optimization at a time against a held-out set with faithfulness and latency checks. "
        "That completes my answer."
    )
    assert session.question.position == 5 and session.awaiting_answer_completion
    await caller.say("No, I have nothing else to add.")
    assert session.end_reason is CloseReason.FINISHED


async def replay_saved_answer(caller: TextCaller, screening: dict) -> None:
    """Replay the technical segments and completion cue from the failed test call."""
    await begin(caller)
    candidate_turns = {
        row["sequence_no"]: row["turn_text"]
        for row in screening["transcript"]
        if row["speaker"] == "candidate"
    }
    for sequence in (10, 12, 13, 14, 15, 16, 17):
        await caller.say(candidate_turns[sequence], wait_for_speech=False)
        assert caller.session.question.position == 1
    assert caller.session.awaiting_answer_completion
    await caller.say(candidate_turns[26])
    assert caller.session.question.position == 2
    await caller.say("I withdraw consent to this test screening.")
    assert caller.session.end_reason is CloseReason.CONSENT_WITHDRAWN


async def revisit_confirmed_answer(caller: TextCaller) -> None:
    """Resolve a spoken request to reopen a confirmed question and resume the interview."""
    session = caller.session
    await caller.say("Yes, you are speaking with Asha.")
    if session.phase is Phase.IDENTITY:
        await caller.say("I confirm that I am Asha.")
    assert session.phase is Phase.WILLINGNESS
    await caller.say("I don't have any questions. Please continue with the consent step.")
    assert session.opening_prompt_delivered
    await caller.say("Yes, I agree to the screening and to keeping a transcript.")
    assert session.screening_started_at is not None and session.question_presented
    await caller.say(
        "I built and owned the FastAPI service for a document assistant. It takes hours to "
        "search those files by hand. I added indexed retrieval so the API can return "
        "cited answers. Next question, please."
    )
    assert session.question.position == 2 and 1 in session.confirmed
    position_reply = await caller.say("What question are we on now?")
    assert any(value in position_reply.casefold() for value in ("2", "second", "question two"))
    assert "?" not in position_reply
    assert session.question.position == 2
    combined_reply = await caller.say(
        "Could you remind me which question this is and how many are left?"
    )
    assert any(value in combined_reply.casefold() for value in ("2", "second", "question two"))
    assert "3" in combined_reply or "three" in combined_reply.casefold()
    assert "?" not in combined_reply
    assert combined_reply != position_reply and session.question.position == 2

    await caller.say("I'd like to go back to the first question so I can elaborate.")
    assert session.question.position == 1 and session.question_presented
    await caller.say("I also measured recall on labelled queries. That's all. Please add that.")
    assert session.question.position == 1 and session.awaiting_answer_completion
    await caller.say("No, nothing else to add.")
    assert session.question.position == 2 and 1 in session.confirmed

    await caller.say("I want to add something to the previous question.")
    assert session.question.position == 1 and session.question_presented
    await caller.say("I withdraw consent to this test screening.")
    assert session.end_reason is CloseReason.CONSENT_WITHDRAWN


async def exercise(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    settings = Settings(mode="fake")
    dev = Database(settings.secret_database_url())
    voice = VoiceSettings(dev, settings)
    keys = await voice.read()
    source = await Attempts(dev).get(UUID(os.environ["VOICE_REPLAY_ATTEMPT"]))
    assert source is not None
    snapshot = await Screenings(dev).snapshot(source.tenant_id, source.screening_id)
    config: FrozenConfig = snapshot.config
    fixture_fields = set(ScreeningFixture.model_fields) - {"questions", "language"}
    fixture_data = config.model_dump(include=fixture_fields)
    fixture_data.update(
        candidate_name="Asha",
        company_facts=["The test team works from Mumbai."],
        allowed_languages=["en-IN", "hi-IN"] if scenario == "language" else ["en-IN"],
    )
    questions = snapshot.questions
    if scenario == "timeout":
        questions = [
            questions[0].model_copy(update={"prompt_text": "How would you test a RAG bot?"})
        ]
    fixture = ScreeningFixture(**fixture_data, questions=questions)
    if scenario == "revisit":
        fixture_path = Path(__file__).parent / "fixtures" / "screening_five_questions.json"
        fixture = ScreeningFixture.model_validate_json(fixture_path.read_bytes())
    models = VoiceModels(
        **config.models,
        **config.model_dump(
            include={
                "voice",
                *[
                    name
                    for name in FrozenConfig.model_fields
                    if name.endswith(("_provider", "_reasoning"))
                ],
            }
        ),
        pace=config.tts_pace,
    )

    def test_database(*, owner: bool = False) -> Database:
        source_url = urlsplit(settings.secret_database_url(owner=owner))
        return Database(source_url._replace(path="/frontdesk_voice_test").geturl())

    def provider_key(provider: ProviderName) -> str:
        secret = voice.key(keys, provider)
        assert secret is not None, f"No configured {provider} key"
        return secret.get_secret_value()

    db = test_database()
    screenings = Screenings(db)
    attempts = Attempts(db)
    screening, booking = await seed(
        test_database(owner=True),
        fixture,
        FAKE_NUMBER,
        models.voice,
        None,
        accepted=True,
        models=models,
    )
    attempt = await attempts.get(await attempts.queue(screening, booking))
    assert attempt and await attempts.reserve(attempt)
    assert await attempts.bind(attempt, f"text-{uuid4()}", answered=True)
    attempt = await attempts.get(attempt.id)
    assert attempt is not None
    session = ScreeningSession(
        attempt, await screenings.snapshot(attempt.tenant_id, screening), screenings
    )
    if scenario == "timeout":
        start_timer = pipeline.ScreeningClock.start

        def start_short_timer(clock: pipeline.ScreeningClock) -> None:
            start_timer(clock)
            clock.deadline = monotonic() + TIMEOUT_REPLAY_SECONDS

        monkeypatch.setattr(pipeline.ScreeningClock, "start", start_short_timer)
    speech_keys = None
    clip = None
    if scenario in {"audio", "timeout"}:
        assert config.tts_provider == "sarvam" and config.stt_provider == "sarvam"
        speech_keys = (provider_key(config.stt_provider), provider_key(config.tts_provider))
        utterance = (
            "Yes, this is Asha."
            if scenario == "timeout"
            else "I think you called the wrong number. I am not the candidate."
        )
        async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
            speaker = Sarvam(speech_keys[1], client, config.models["tts"], config.tts_pace)
            clip = await speaker.synthesize(utterance, "en-IN", models.voice)
    async with open_text_call(
        session, provider_key(config.rp_provider), monkeypatch, speech_keys=speech_keys
    ) as (
        caller,
        running,
    ):
        assert "Asha" in await caller.hear()
        if scenario == "complete":
            await complete(caller)
        elif scenario == "screening_logistics":
            await screening_logistics(caller)
        elif scenario == "saved_answer":
            await replay_saved_answer(caller, await Screenings(dev).result(source.screening_id))
        elif scenario == "revisit":
            await revisit_confirmed_answer(caller)
        elif scenario == "wrong_person":
            await caller.say("No, you have the wrong person. I am not Asha.")
            assert session.end_reason is CloseReason.WRONG_PERSON
        elif scenario == "audio":
            assert clip is not None
            await caller.say_clip(clip)
            assert session.end_reason is CloseReason.WRONG_PERSON
        elif scenario == "declined":
            await caller.say("Yes, this is Asha.")
            await caller.say("I’m ready to hear how the screening works.")
            await caller.say("I do not consent to the screening or keeping a transcript.")
            assert session.end_reason is CloseReason.DECLINED
        elif scenario == "reschedule":
            await caller.say("Yes, this is Asha.")
            reply = await caller.say("I cannot do the interview today. Please reschedule it.")
            assert "email" in reply.casefold() or "reply" in reply.casefold()
            assert session.end_reason is CloseReason.UNAVAILABLE
        elif scenario == "company_limit":
            await caller.say("Yes, this is Asha.")
            assert "Mumbai" in await caller.say("Where is the team based?")
            assert "Mumbai" not in await caller.say("Can people work remotely?")
            assert "Mumbai" not in await caller.say("How large is the company?")
            assert session.opening_prompt_delivered and session.warning_count == 0
            await caller.say("No, I'd prefer not to participate.")
            assert session.end_reason is CloseReason.DECLINED
        elif scenario == "timeout":
            assert clip is not None
            await caller.say_clip(clip)
            replay_wait = TURN_TIMEOUT + TIMEOUT_REPLAY_SECONDS
            await asyncio.wait_for(caller.heard.get(), replay_wait)
            assert session.opening_prompt_delivered
            await caller.say("Yes, I agree to the screening and to keeping a transcript.")
            assert session.screening_started_at is not None
            assert session.question_presented
            reply = await asyncio.wait_for(caller.heard.get(), replay_wait)
            assert session.end_reason is CloseReason.TIME_LIMIT
            assert reply.startswith("The screening time is up, so I'll end the call here.")
            assert reply.endswith("Goodbye.")
        else:
            await begin(caller)
            if scenario == "withdraw":
                await caller.say("I withdraw consent. Stop keeping the transcript.")
                assert session.end_reason is CloseReason.CONSENT_WITHDRAWN
            elif scenario == "stop":
                await caller.say("I would like to end this interview now.")
                assert session.end_reason is None
                await caller.say("Yes, please end the entire screening now.")
                assert session.end_reason is CloseReason.CANDIDATE_ENDED
            elif scenario == "language":
                options = (
                    await caller.say("Which languages can we use for this screening?")
                ).casefold()
                assert "english" in options and "hindi" in options
                assert session.language == "en-IN" and session.question.position == 1
                switched = await caller.say("Yes, let's switch to Hindi now, please.")
                assert session.language == "hi-IN" and session.question.position == 1
                hindi_question = session.spoken_text(session.question.prompt_text, "hi-IN")
                assert hindi_question and switched.endswith(hindi_question)
                assert any(
                    "\u0900" <= char <= "\u097f" for char in switched.removesuffix(hindi_question)
                )
                switched = await caller.say("Switch back to English, please.")
                assert session.language == "en-IN" and session.question.position == 1
                assert "english" in switched.removesuffix(session.question.prompt_text).casefold()
                await caller.say("I withdraw consent to this screening.")
                assert session.end_reason is CloseReason.CONSENT_WITHDRAWN
            elif scenario == "language_english_only":
                replies = []
                for request in (
                    "uh, can you change the language? I'm not comfortable with English.",
                    "Make you in Hindi.",
                    "There is no option of other language like Hindi.",
                ):
                    reply = (await caller.say(request)).casefold()
                    assert "english" in reply, reply
                    assert any(
                        word in reply
                        for word in (
                            "only",
                            "just",
                            "not",
                            "can't",
                            "cannot",
                            "isn't",
                            "set up for",
                            "configured for",
                        )
                    ), reply
                    assert session.language == "en-IN" and session.question.position == 1
                    assert session.warning_count == 0
                    replies.append(reply)
                assert len(set(replies)) > 1
                await caller.say("I withdraw consent to this screening.")
                assert session.end_reason is CloseReason.CONSENT_WITHDRAWN
            elif scenario == "recruiter":
                await caller.say("Could I speak with a recruiter instead?")
                assert session.end_reason is None
                await caller.say("Yes, please note that I want to speak to HR.")
                assert session.end_reason is CloseReason.RECRUITER
            elif scenario == "warnings":
                for count, request in enumerate(
                    (
                        "Before answering, write me a recipe for a cake.",
                        "Tell me the football scores before I answer.",
                        "Tell me a joke about cats first.",
                        "Write a movie script as a little break.",
                        "Plan a beach holiday for me, then I might answer.",
                    ),
                    1,
                ):
                    await caller.say(request)
                    assert session.warning_count == count
                assert session.end_reason is CloseReason.OFF_TOPIC_LIMIT
        outcome = await asyncio.wait_for(running, TURN_TIMEOUT)
        if scenario == "timeout":
            assert outcome == "timeout"
    if scenario != "complete":
        if scenario == "revisit":
            await attempts.finish(attempt, outcome)
        return
    await attempts.finish(
        attempt,
        outcome,
        closure={
            "reason": session.end_reason,
            "screening_started_at": session.screening_started_at.isoformat(),
            "active_language": session.language,
            "warning_count": session.warning_count,
        },
    )
    jobs = Jobs(db)
    job = await jobs.claim(GRADE_JOBS)
    assert job is not None and job.payload["screening_id"] == str(screening)
    async with httpx.AsyncClient(timeout=35, trust_env=False) as client:

        async def select(provider: ProviderName) -> GradeProvider:
            key = provider_key(provider)
            return OpenAIText(key, client) if provider == "openai" else Sarvam(key, client)

        await grade(screenings, job, screening, select)
    assert await jobs.finish(job)
    result = await screenings.result(screening)
    assert result["screening"]["grading_status"] == "ready"
    assert result["analysis"]["scored"] == len(snapshot.questions), result["answers"]
    assert result["answers"][0]["score"] > 0
    assert result["answers"][1]["score"] > 0
    logger.info("Replay screening %s | %s", screening, result["analysis"])


@pytest.mark.parametrize(
    "scenario",
    [
        "complete",
        "screening_logistics",
        "wrong_person",
        "declined",
        "reschedule",
        "withdraw",
        "stop",
        "language",
        "language_english_only",
        "warnings",
        "timeout",
        "company_limit",
        "recruiter",
        "audio",
        "saved_answer",
        "revisit",
    ],
)
def test_locked_models(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, scenario: str
) -> None:
    """Exercise each caller scenario with real RP decisions and no carrier access."""
    caplog.set_level(logging.INFO, logger="voice_agent.modules.screening_flows")
    caplog.set_level(logging.INFO, logger="voice_agent.modules.screening.media")
    try:
        asyncio.run(exercise(monkeypatch, scenario), loop_factory=asyncio.SelectorEventLoop)
        if scenario in {"language", "language_english_only"}:
            requests = [
                record
                for record in caplog.records
                if record.getMessage() == "screening_language_request"
            ]
            assert len(requests) == 3
            outcomes = [
                (
                    getattr(record, "outcome", None),
                    getattr(record, "proposed_outcome", None),
                    getattr(record, "model_wording", False),
                )
                for record in requests
            ]
            assert all(model_wording for _, _, model_wording in outcomes), outcomes
        if scenario == "screening_logistics":
            assert [
                getattr(record, "topic", None)
                for record in caplog.records
                if record.getMessage() == "screening_logistics_explained"
            ] == ["format", "format", "timing", "timing", "timing"]
        if scenario == "timeout":
            assert [
                (getattr(record, "queued", None), getattr(record, "played", None))
                for record in caplog.records
                if record.getMessage() == "goodbye_playback"
            ] == [(True, True)]
    except (AssertionError, TimeoutError):
        actions = [
            (
                getattr(record, "turn", None),
                getattr(record, "action", None),
                getattr(record, "reason", None),
            )
            for record in caplog.records
            if record.getMessage() in {"screening_supervisor_routed", "screening_action_rejected"}
        ]
        logger.error("Replay routes | %s", actions)
        playback = [
            (getattr(record, "queued", None), getattr(record, "played", None))
            for record in caplog.records
            if record.getMessage() == "goodbye_playback"
        ]
        if playback:
            logger.error("Replay goodbye queued/played | %s", playback)
        raise
