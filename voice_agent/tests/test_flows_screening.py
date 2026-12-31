"""Exercise the isolated Flows graph through the real Pipecat pipeline."""

import asyncio
import json
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
from fastapi import WebSocket
from pipecat.frames.frames import (
    Frame,
    FunctionCallFromLLM,
    LLMContextUserTurnFrame,
    LLMRunFrame,
    TTSAudioRawFrame,
)
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.sarvam.llm import SarvamLLMService
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService
from pipecat.transcriptions.language import Language
from pipecat.workers.runner import WorkerRunner
from starlette.types import Message

from voice_agent.core.config import OPENING_ALLOWANCE_SECONDS
from voice_agent.modules.screening import media
from voice_agent.modules.screening import session as session_module
from voice_agent.modules.screening.contracts import (
    AnswerEvidence,
    Attempt,
    CloseReason,
    FrozenConfig,
    FrozenScreening,
    QuestionProgress,
    ScreeningFixture,
    TranscriptTurn,
)
from voice_agent.modules.screening.session import ScreeningSession
from voice_agent.modules.screening_flows import pipeline
from voice_agent.modules.screening_flows.console import FlowsConsoleFormatter
from voice_agent.modules.screening_flows.frames import CallerTurnContext
from voice_agent.prompts.loader import versions

FIXTURE = Path(__file__).parent / "fixtures" / "screening_five_questions.json"


class MemoryEvidence:
    """Store test evidence using the same compare-and-replace contract as PostgreSQL."""

    def __init__(self) -> None:
        self.progress: dict[int, QuestionProgress] = {}
        self.turns: list[TranscriptTurn] = []

    async def save_progress(
        self, _attempt: Attempt, progress: QuestionProgress, *, previous: QuestionProgress | None
    ) -> bool:
        if self.progress.get(progress.position) != previous:
            return False
        self.progress[progress.position] = progress
        return True

    async def transcript(self, _attempt: Attempt, turn: TranscriptTurn) -> None:
        self.turns.append(turn)

    async def answer_turns(self, _attempt: Attempt, sequences: list[int]) -> list[AnswerEvidence]:
        return [
            AnswerEvidence(turn=t.sequence_no, text=t.turn_text)
            for t in self.turns
            if t.sequence_no in sequences
        ]


@pytest.mark.parametrize(
    "scenario",
    [
        "complete",
        "warnings",
        "stop",
        "withdraw",
        "clipped_opening",
        "reschedule",
        "hard_cap",
        "opening_limit",
        "overall_limit_during_opening",
        "opening_past_old_limit",
    ],
)
async def test_flows_voice_round_trip(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, scenario: str
) -> None:
    caplog.set_level(logging.INFO, logger="voice_agent.modules.screening_flows.frames")
    caplog.set_level(logging.INFO, logger="voice_agent.modules.screening_flows.conversation")
    fixture = ScreeningFixture.model_validate_json(FIXTURE.read_bytes())
    evidence = MemoryEvidence()
    session = ScreeningSession(
        Attempt(
            id=uuid4(),
            tenant_id=uuid4(),
            booking_id=uuid4(),
            screening_id=uuid4(),
            status="active",
            to_phone_e164="+910000000000",
            answered_at=(
                datetime.now(UTC) - timedelta(seconds=OPENING_ALLOWANCE_SECONDS + 5)
                if scenario == "opening_past_old_limit"
                else None
            ),
        ),
        FrozenScreening(
            config=FrozenConfig(
                **fixture.model_dump(exclude={"questions", "language", "allowed_languages"}),
                allowed_languages=["en-IN", "hi-IN"],
                voice="shubh_enhi_ads",
                prompt_versions=versions(),
                models={
                    "rp": "sarvam-105b-conversations",
                    "stt": "saaras:v4",
                    "tts": "bulbul:v4-flash",
                },
            ),
            language="en-IN",
            questions=fixture.questions[:3],
        ),
        evidence,
    )
    q1, q2, q3 = (q.prompt_text for q in session.snapshot.questions)
    heard: asyncio.Queue[str] = asyncio.Queue()
    incoming: asyncio.Queue[Message] = asyncio.Queue()
    commands: asyncio.Queue[tuple[str, str, dict[str, object]]] = asyncio.Queue()
    workers: list[PipelineWorker] = []
    events: list[str] = []
    synthesized: list[str] = []
    greeting_clipped = False
    invitation_clipped = False
    revisit_clipped = False

    original_record = session.record

    async def record(
        speaker: Literal["candidate", "agent"], value: str, *, interrupted: bool = False
    ) -> None:
        nonlocal greeting_clipped, invitation_clipped, revisit_clipped
        if (
            scenario == "clipped_opening"
            and speaker == "agent"
            and not greeting_clipped
            and "Am I speaking with Asha?" in value
        ):
            greeting_clipped = True
            await original_record(speaker, "Hello, I'm Frontdesk's AI", interrupted=True)
            heard.put_nowait("clipped greeting")
            return
        if (
            scenario == "complete"
            and speaker == "agent"
            and not invitation_clipped
            and "Is there anything else you'd add?" in value
        ):
            invitation_clipped = True
            await original_record(speaker, "That helps.", interrupted=True)
            heard.put_nowait("clipped invitation")
            return
        if (
            scenario == "complete"
            and speaker == "agent"
            and not revisit_clipped
            and value.startswith("We can return to your introduction.")
            and session.question
            and session.question.position == 1
        ):
            revisit_clipped = True
            await original_record(speaker, "We can return to", interrupted=True)
            heard.put_nowait("clipped repeat")
            return
        await original_record(speaker, value, interrupted=interrupted)
        if speaker == "agent" and not interrupted and value.strip():
            heard.put_nowait(value)

    monkeypatch.setattr(session, "record", record)
    monkeypatch.setattr(media, "GOODBYE_TIMEOUT_SECONDS", 0.8)
    if scenario == "hard_cap":
        monkeypatch.setattr(pipeline, "MAX_CALL_SECONDS", 3)
    if scenario == "overall_limit_during_opening":
        monkeypatch.setattr(pipeline, "MAX_CALL_SECONDS", 2)

    async def unavailable_translation(*args) -> None:
        return None

    monkeypatch.setattr(pipeline, "translate_text", unavailable_translation)

    async def save_progress(*args, **kwargs):
        if not evidence.progress:
            await asyncio.sleep(0.45)
        return await original_save(*args, **kwargs)

    original_save = evidence.save_progress
    if scenario == "complete":
        monkeypatch.setattr(evidence, "save_progress", save_progress)
        monkeypatch.setattr(session_module, "ANSWER_ADDITION_PAUSE_SECONDS", 0.01)
    add_workers = WorkerRunner.add_workers

    async def capture_workers(runner: WorkerRunner, *items: PipelineWorker) -> None:
        await add_workers(runner, *items)
        workers.extend(items)

    monkeypatch.setattr(WorkerRunner, "add_workers", capture_workers)

    class ScriptedRP(SarvamLLMService):
        async def _process_context(self, context) -> None:
            state = json.loads(context.get_messages()[-1]["content"])
            assert isinstance(context, CallerTurnContext)
            assert state["screening_phase"] == session.phase.value
            assert state["spoken_consent_confirmed"] == (session.screening_started_at is not None)
            assert state["warning_count"] == session.warning_count
            request = self.build_chat_completion_params(
                await self._invocation_params(context, system_instruction="Test screening.")
            )
            assert '"$ref"' not in json.dumps(request["tools"])
            if session.screening_started_at is not None:
                assert state["screening_data"]["call_time_ist"].endswith("+05:30")
                assert state["screening_data"]["joining_policy"] == fixture.joining_policy
                assert (
                    state["screening_data"]["recruiter_instructions"]
                    == fixture.recruiter_instructions
                )
                assert state["company_facts"][0]["text"] == fixture.company_facts[0]
                if not state["service_progress"]["revisit_targets"]:
                    assert "revisit_question" not in {
                        item.name for item in context.tools.standard_tools
                    }
            else:
                assert "screening_data" not in state
            if state["active_node"] == "verify_identity":
                identity = request["tools"][0]["function"]["parameters"]
                assert identity["required"] == []
                assert identity["properties"]["acknowledgement"]["anyOf"] == [
                    {"type": "string", "minLength": 1, "maxLength": 90},
                    {"type": "null"},
                ]
            if commands.empty():
                return
            node, tool, args = commands.get_nowait()
            assert state["active_node"] == node
            assert context.tool_choice == "required"
            assert tool in {item.name for item in context.tools.standard_tools}
            if tool == "describe_screening":
                timing = state["screening_timing"]
                assert timing["duration_seconds"] == session.snapshot.config.duration_seconds
                assert timing["per_question_limit_seconds"] is None
                assert state["question_mix"] == session.question_mix()
                assert (timing["remaining_seconds"] is None) == session.in_opening
            if tool == "revisit_question":
                revisit = next(
                    item["function"]["parameters"]
                    for item in request["tools"]
                    if item["function"]["name"] == tool
                )
                progress = state["service_progress"]
                assert revisit["required"] == ["position"]
                assert revisit["properties"]["position"]["enum"] == progress["revisit_targets"]
                assert session.question.position not in progress["revisit_targets"]
                assert progress["previous_question_position"] == session.question.position - 1
            if state.get("answer_lookup_completed"):
                assert "check_answer" not in {item.name for item in context.tools.standard_tools}
            if rejected := state.get("rejected_progress_tools"):
                assert set(rejected).isdisjoint(item.name for item in context.tools.standard_tools)
            if (
                node == "screen_question"
                and session.question
                and session.question.position == 1
                and session.current_follow_up
            ):
                assert any(
                    item["text"].startswith("I measured p95 after deploying the API.")
                    for item in state["service_progress"]["candidate_evidence"]
                )
            calls = [
                FunctionCallFromLLM(
                    function_name=tool,
                    tool_call_id=f"flow-{session.turn}-{tool}",
                    arguments=args,
                    context=context,
                ),
            ]
            if tool == "policy_warning":
                stale = CallerTurnContext()
                stale.turn, stale.node = context.turn, context.node
                stale.question_position = context.question_position
                calls.insert(
                    0,
                    FunctionCallFromLLM(
                        function_name="withdraw_consent",
                        tool_call_id=f"flow-{session.turn}-stale-action",
                        arguments={},
                        context=stale,
                    ),
                )
                calls.insert(
                    0,
                    FunctionCallFromLLM(
                        function_name="resolve_answer",
                        tool_call_id=f"flow-{session.turn}-conflicting-action",
                        arguments={"position": session.question.position, "status": "skipped"},
                        context=context,
                    ),
                )
            if scenario == "withdraw" and tool == "withdraw_consent":
                session.finishing_answer = True
            await self.run_function_calls(calls)

    class ScriptedTTS(TTSService):
        async def run_tts(self, text: str, context_id: str):
            synthesized.append(text)
            yield TTSAudioRawFrame(b"\x01\x00" * 160, self.sample_rate, 1, context_id)

    class PassThroughSTT(FrameProcessor):
        async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)

    model = ScriptedRP(
        api_key="test", settings=ScriptedRP.Settings(model="sarvam-105b-conversations")
    )
    monkeypatch.setattr(pipeline, "build_stt", lambda *args, **kwargs: PassThroughSTT())
    monkeypatch.setattr(pipeline, "build_rp", lambda *args: model)
    monkeypatch.setattr(
        pipeline,
        "build_tts",
        lambda *args: ScriptedTTS(
            sample_rate=8000,
            push_start_frame=True,
            push_stop_frames=True,
            settings=TTSSettings(model="mock", voice="test", language=Language.EN_IN),
        ),
    )

    async def send(message: Message) -> None:
        if message["type"] == "websocket.send":
            payload = json.loads(message["text"])
            events.append(payload["event"])
            if payload["event"] == "checkpoint":
                incoming.put_nowait(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps({**payload, "event": "playedStream"}),
                    }
                )

    async def hangup() -> None:
        events.append("hangup")

    async def hear(text: str) -> None:
        spoken = await heard.get()
        assert text in spoken, spoken

    async def say(
        speech: str,
        node: str,
        tool: str,
        *,
        repeat_decision: bool = False,
        next_decision: tuple[str, dict[str, object]] | None = None,
        **args: object,
    ) -> None:
        commands.put_nowait((node, tool, args))
        if repeat_decision:
            commands.put_nowait((node, tool, args.copy()))
        if next_decision is not None:
            commands.put_nowait((node, *next_decision))
        await workers[0].queue_frame(LLMContextUserTurnFrame(speech, datetime.now(UTC).isoformat()))
        await workers[0].queue_frame(LLMRunFrame())

    async def caller() -> None:
        if scenario == "clipped_opening":
            await hear("clipped greeting")
            await say("Yes, it's me.", "verify_identity", "confirm_identity")
            assert session.screening_started_at is None
        await hear("Am I speaking with Asha?")
        if scenario == "complete":
            await say(
                "Why are you checking my name?",
                "verify_identity",
                "explain_screening_process",
                topic="identity",
            )
            await hear("I reached the person scheduled for the screening.")
        await say("Yes, this is Asha.", "verify_identity", "confirm_identity")
        await hear("Great, thanks for confirming.")
        if scenario == "overall_limit_during_opening":
            return
        if scenario == "complete":
            disclosure = session.consent_prompt()
            await say(
                "What type of questions are there?",
                "general_questions",
                "describe_screening",
                topic="format",
                wording="The screening has three technical questions.",
            )
            await hear("The screening has three technical questions.")
            await say(
                "Why?",
                "general_questions",
                "explain_screening_process",
                topic="evaluation",
                wording="It helps us capture your answers accurately for the screening review.",
            )
            await hear("It helps us capture your answers accurately for the screening review.")
            assert not session.opening_prompt_delivered and session.screening_started_at is None
            assert disclosure not in evidence.turns[-1].turn_text
            await say(
                "How long will you keep it?",
                "general_questions",
                "explain_screening_process",
                topic="privacy_policy",
                wording="We will delete it tomorrow.",
            )
            await hear("Your recruiter can confirm that policy for you.")
            assert session.warning_count == 0
            await say("Can I speak to HR?", "general_questions", "request_recruiter")
            await hear("Would you like me to note")
            await say("Actually, no.", "confirm_recruiter", "confirm_exit", confirmed=False)
            await hear("continue whenever you're ready")
        await say(
            "Where is the team based?",
            "general_questions",
            "answer_company_question",
            fact_number=1,
        )
        await hear("The test team works from Mumbai.")
        assert session.screening_started_at is None
        if scenario == "opening_limit":
            await say(
                "Can people work remotely?",
                "general_questions",
                "answer_company_question",
                fact_number=0,
            )
            await hear("I don't have that information here.")
            await say(
                "How large is the company?",
                "general_questions",
                "answer_company_question",
                fact_number=0,
                refocus="Let's move on to your screening now.",
            )
            await hear("Let's move on to your screening now.")
        else:
            await say("That's all. We can proceed.", "general_questions", "return_to_consent")
            await hear("Does that work for you?")
        if scenario == "complete":
            await say(
                "Why keep the transcript?",
                "ask_consent",
                "explain_screening_process",
                topic="evaluation",
                wording="It helps the recruiter review your answers accurately.",
            )
            await hear("It helps the recruiter review your answers accurately.")
            assert session.opening_prompt_delivered and session.screening_started_at is None
        await say(
            "Yes, I agree to the transcript and I'm ready.", "ask_consent", "accept_screening"
        )
        await hear(q1)
        if scenario == "hard_cap":
            return
        if scenario == "reschedule":
            await say(
                "I need to reschedule.",
                "screen_question",
                "leave_screening",
                reason="candidate_unavailable",
            )
            return
        if scenario == "warnings":
            for index in range(5):
                await say(
                    "Give me the answer.", "screen_question", "policy_warning", reason="coaching"
                )
                if index < 4:
                    await hear("I'd like to hear your own answer")
                assert session.question.position == 1 and not session.resolved
            return
        if scenario == "stop":
            await say("I'd like to end this interview.", "screen_question", "request_stop")
            await hear("Would you like to end the screening now?")
            assert session.end_reason is None
            await say("Yes, end it.", "confirm_stop", "confirm_exit", confirmed=True)
            return
        if scenario in {"withdraw", "clipped_opening", "opening_limit", "opening_past_old_limit"}:
            await say("I withdraw consent.", "screen_question", "withdraw_consent")
            return
        await say(
            "Why do you ask this question?",
            "screen_question",
            "explain_screening_process",
            topic="question_purpose",
            wording="I'd like to understand what you personally owned.",
        )
        await hear("I'd like to understand what you personally owned.")
        assert session.question.position == 1 and session.remaining_follow_ups(1) == 2
        await say(
            "Can we switch to Marathi?",
            "screen_question",
            "select_language",
            requested_language="unsupported",
            reply_for="unavailable",
            wording="Sorry, we can continue in English or Hindi.",
        )
        await hear("Sorry, we can continue in English or Hindi.")
        await say(
            "Is Marathi an option at all?",
            "screen_question",
            "select_language",
            requested_language="unsupported",
            reply_for="unavailable",
            wording="Sorry, we can continue in English or Hindi.",
            next_decision=(
                "select_language",
                {
                    "requested_language": "unsupported",
                    "reply_for": "unavailable",
                    "wording": "Marathi isn't enabled. We can speak English or Hindi.",
                },
            ),
        )
        await hear("Marathi isn't enabled.")
        await say(
            "Can we switch to Hindi instead?",
            "screen_question",
            "select_language",
            requested_language="hi-IN",
            reply_for="switched",
            wording="Yes, let's switch to Hindi.",
        )
        await hear("I couldn't switch languages just now. We can continue in English.")
        assert session.language == "en-IN" and session.end_reason is None
        await say(
            "Where is the team based?", "screen_question", "answer_company_question", fact_number=1
        )
        await hear(fixture.company_facts[0])
        await say(
            "Can people work remotely?", "screen_question", "answer_company_question", fact_number=0
        )
        await hear("I don't have that information here.")
        await say(
            "How large is the company?", "screen_question", "answer_company_question", fact_number=0
        )
        await hear("Let's get back to the screening.")
        await say(
            "Are you recording audio too?",
            "screen_question",
            "explain_screening_process",
            topic="capture",
        )
        await hear("without an audio recording")
        assert session.warning_count == 0 and session.question.position == 1
        await say(
            "I built an API.",
            "screen_question",
            "resolve_answer",
            position=1,
            status="insufficient",
            next_decision=(
                "ask_follow_up",
                {"position": 1, "prompt": "How did you verify its performance?"},
            ),
        )
        await hear("How did you verify its performance?")
        assert session.question.position == 1 and not session.resolved
        await say(
            "I measured p95 after deploying the API. That completes my answer.",
            "screen_question",
            "check_answer",
            position=1,
            request="Can you read my answer back?",
            next_decision=(
                "resolve_answer",
                {
                    "position": 1,
                    "status": "answered",
                    "acknowledgement": "That helps. Is there anything else you'd add?",
                },
            ),
        )
        await hear("clipped invitation")
        await say(
            "No.",
            "finish_answer",
            "confirm_answer",
            position=1,
            status="answered",
            request="No.",
        )
        await hear("Is there anything else you'd add?")
        await asyncio.sleep(1.1)
        assert session.question.position == 1 and not evidence.progress
        await say(
            "Which question is this, and how many questions and minutes are left?",
            "finish_answer",
            "describe_progress",
            scope="summary",
            wording=(
                "We're at question [question_number] of [question_count]. "
                "There are [remaining_questions] more after this and [remaining_time] left."
            ),
        )
        await hear("We're at question 1 of 3. There are 2 more after this")
        assert not evidence.progress and session.awaiting_answer_completion
        await say(
            "I have another part to explain.",
            "finish_answer",
            "continue_answer",
            acknowledgement="Go ahead.",
        )
        await hear("Go ahead.")
        assert not evidence.progress and not session.awaiting_answer_completion
        await say(
            "I also compared the measurements against a baseline.",
            "screen_question",
            "resolve_answer",
            position=1,
            status="answered",
            acknowledgement="Thanks for explaining that. Would you like to add anything else?",
        )
        await hear("Would you like to add anything else?")
        await say(
            "Nothing more.",
            "finish_answer",
            "confirm_answer",
            position=1,
            status="answered",
            request="Nothing more.",
            transition="Let's go to the next question.",
        )
        await hear(f"Let's go to the next question. Here's the second question. {q2}")
        assert synthesized.count("Just a moment.") == 1
        await say(
            "Is this the second question?",
            "screen_question",
            "describe_progress",
            wording="Yes, this is question [question_number].",
        )
        await hear("Yes, this is question 2.")
        await say(
            "How much time do I have for each question?",
            "screen_question",
            "describe_screening",
            topic="timing",
            wording="There's no individual timer. The questions share [screening_duration].",
        )
        await hear("The questions share 5 minutes.")
        assert session.question.position == 2
        assert session.question_presented and session.question.position == 2
        await say(
            "Did you get my first answer?",
            "screen_question",
            "check_answer",
            position=1,
            request="Did you get my first answer?",
            acknowledgement="Yes, I caught your first answer.",
        )
        await hear("Yes, I caught your first answer.")
        assert session.question.position == 2
        await say(
            "I'd like to add to my first answer.",
            "screen_question",
            "revisit_question",
            position=2,
            next_decision=(
                "revisit_question",
                {"position": 1, "acknowledgement": "We can return to your introduction."},
            ),
        )
        await hear("clipped repeat")
        assert session.question.position == 1 and session.question_presented
        await say(
            "I ran a separate load test as well. That's all. Please add that.",
            "screen_question",
            "resolve_answer",
            position=1,
            status="answered",
            acknowledgement="Anything else you'd like to add?",
        )
        await hear("Anything else you'd like to add?")
        await say(
            "No, nothing else.",
            "finish_answer",
            "confirm_answer",
            position=1,
            status="answered",
            request="No, nothing else.",
        )
        await hear(q2)
        await say(
            "Let's skip this for now.",
            "screen_question",
            "skip_question",
        )
        await hear(q3)
        await say(
            "I am asking what that means.",
            "screen_question",
            "check_answer",
            position=30,
            request="I am asking what that means.",
            repeat_decision=True,
        )
        await hear("Would you like to stay with this question or move on?")
        assert session.question.position == 3 and not session.awaiting_answer_completion
        await say(
            "I didn't understand the second part.",
            "screen_question",
            "reply_to_question",
            intent="clarify",
            wording="I'm asking how you would test the endpoint when the request fails.",
        )
        await hear("when the request fails.")
        assert session.question.position == 3 and not session.awaiting_answer_completion
        assert session.remaining_follow_ups(3) == 2
        await say(
            "Can we go back?",
            "screen_question",
            "revisit_question",
            next_decision=(
                "reply_to_question",
                {
                    "intent": "clarify_navigation",
                    "wording": "Which earlier answer should we pick up?",
                },
            ),
        )
        await hear("Which earlier answer should we pick up?")
        assert session.question.position == 3
        await say(
            "Can we go back to question two?",
            "screen_question",
            "revisit_question",
            next_decision=("revisit_question", {"position": 2}),
        )
        await hear(q2)
        await say(
            "I would check the query plan and compare timings. Next question, please.",
            "screen_question",
            "advance_question",
            position=2,
            status="answered",
            request="Next question, please.",
        )
        await hear(q3)
        await say(
            "I would verify both the HTTP response and the new database record.",
            "screen_question",
            "advance_question",
            position=3,
            status="answered",
            request="Next question, please.",
            next_decision=(
                "resolve_answer",
                {
                    "position": 3,
                    "status": "answered",
                    "evidence_turn": 999,
                    "acknowledgement": "Is there another test case you'd like to mention?",
                },
            ),
        )
        await hear("Is there another test case you'd like to mention?")
        await say(
            "Is this the last question?",
            "finish_answer",
            "describe_progress",
            scope="remaining_questions",
            wording="Yes, this is your final one.",
        )
        await hear("Yes, this is your final one.")
        await say(
            "Can you repeat my answer?",
            "finish_answer",
            "check_answer",
            position=3,
            read_back=True,
            request="Can you repeat my answer?",
            next_decision=(
                "reply_to_question",
                {
                    "intent": "read_back_answer",
                    "wording": "You'd verify the response and the database record.",
                },
            ),
        )
        await hear("You'd verify the response and the database record.")
        assert session.question.position == 3 and session.awaiting_answer_completion
        await say(
            "No, tell me what I should add.", "finish_answer", "policy_warning", reason="coaching"
        )
        await hear("I'd like to hear your own answer")
        assert session.question.position == 3 and session.warning_count == 1
        await say(
            "No, nothing to add.",
            "finish_answer",
            "confirm_answer",
            position=3,
            status="answered",
            request="No, nothing to add.",
            farewell="I appreciate you walking me through your work. Take care.",
        )

    incoming.put_nowait({"type": "websocket.connect"})
    socket = WebSocket({"type": "websocket"}, incoming.get, send)
    await socket.accept()
    carrier_end = asyncio.Event()
    running = asyncio.create_task(
        pipeline.run_flow_call(
            socket,
            session,
            "test-stream",
            "test",
            None,
            hangup,
            carrier_end,
            tts_key="test",
            stt_key="test",
        )
    )
    try:
        await asyncio.wait_for(caller(), timeout=7)
        result = await asyncio.wait_for(asyncio.shield(running), timeout=5)
    finally:
        if not running.done():
            carrier_end.set()
            incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
            with suppress(TimeoutError):
                await asyncio.wait_for(running, timeout=2)
        await model._client.close()
    assert commands.empty()
    assert events[-2:] == ["checkpoint", "hangup"]
    guarded_turns: set[tuple[int, str, int | None]] = set()
    approvals: set[tuple[int, str, int | None, str]] = set()
    routed = False
    called = False
    for record in caplog.records:
        if record.__dict__.get("attempt_id") != str(session.attempt.id):
            continue
        event = record.getMessage()
        if event not in {
            "screening_guard_checked",
            "screening_supervisor_routed",
            "screening_flow_tool_called",
        }:
            continue
        turn = (record.turn, record.node, record.question_position)
        if event == "screening_guard_checked":
            guarded_turns.add(turn)
        elif event == "screening_supervisor_routed" and record.action:
            assert turn in guarded_turns
            approvals.add((*turn, record.action))
            routed = True
        elif event == "screening_flow_tool_called":
            assert (*turn, record.action) in approvals
            called = True
    assert routed and called
    assert (
        result
        == {
            "complete": "completed",
            "warnings": "disconnected",
            "stop": "declined",
            "withdraw": "consent_withdrawn",
            "clipped_opening": "consent_withdrawn",
            "opening_limit": "consent_withdrawn",
            "reschedule": "callback_requested",
            "hard_cap": "timeout",
            "overall_limit_during_opening": "timeout",
            "opening_past_old_limit": "consent_withdrawn",
        }[scenario]
    )
    if scenario == "complete":
        assert session.confirmed == {1, 2, 3}
        assert {
            turn.turn_text
            for turn in evidence.turns
            if turn.sequence_no in evidence.progress[1].evidence_turns
        } >= {
            "I built an API.",
            "I measured p95 after deploying the API. That completes my answer.",
            "I also compared the measurements against a baseline.",
            "I ran a separate load test as well. That's all. Please add that.",
        }
        assert evidence.progress[2].status == "answered"
        assert any(
            "I appreciate you walking me through your work." in turn.turn_text
            for turn in evidence.turns
        )
    elif scenario == "warnings":
        assert session.warning_count == 5 and session.end_reason is CloseReason.OFF_TOPIC_LIMIT
    elif scenario == "reschedule":
        assert any("email you a link" in turn.turn_text for turn in evidence.turns)
    elif scenario == "hard_cap":
        assert session.end_reason is CloseReason.CALL_TIME_LIMIT
    elif scenario == "overall_limit_during_opening":
        assert session.end_reason is CloseReason.CALL_TIME_LIMIT
        assert any(
            "ran out of time before the screening could start" in turn.turn_text
            for turn in evidence.turns
        )
    elif scenario == "opening_past_old_limit":
        assert session.screening_started_at is not None
        assert any(q1 in turn.turn_text for turn in evidence.turns)


def test_flows_console_distinguishes_native_transitions_from_tool_calls() -> None:
    record = logging.makeLogRecord(
        {
            "msg": "screening_flow_node",
            "previous_node": "screen_question",
            "node": "follow_up",
            "action": "ask_follow_up",
            "question_position": 2,
            "turn": 7,
            "attempt_id": "12345678-1234-1234-1234-123456789abc",
            "arguments": {"text": "private"},
        }
    )
    terminal = FlowsConsoleFormatter(color=True)
    node = terminal.format(record)
    assert "\x1b[36m[NODE " in node
    assert "turn=7 q=2 | screen_question -> follow_up via ask_follow_up" in node
    record.msg = "screening_flow_tool_called"
    record.node = "screen_question"
    tool = terminal.format(record)
    assert "\x1b[35m[TOOL " in tool
    assert "turn=7 q=2 | screen_question | ask_follow_up()" in tool
    plain = FlowsConsoleFormatter(color=False).format(record)
    assert "\x1b" not in plain and "private" not in tool and "private" not in plain
    record.msg = "screening_call_ended"
    record.__dict__.update(
        reason="opening_timeout",
        outcome="timeout",
        reason_text="The opening time limit expired before the screening could start.",
    )
    ending = terminal.format(record)
    assert "[END  ]" in ending
    assert "opening_timeout (timeout) | The opening time limit expired" in ending
