"""Build the live node graph and connect it to the screening domain."""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil
from time import monotonic

from pipecat.flows import NO_RESPONSE, FlowManager, FlowsFunctionSchema, NodeConfig
from pipecat.flows.types import (
    ConsolidatedFunctionResult,
    FlowArgs,
    FlowsDirectFunction,
    NodeEntered,
)
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from voice_agent.core.config import SCREENING_TIMEZONE, SECONDS_PER_MINUTE
from voice_agent.core.observability import annotate, observe
from voice_agent.modules.screening.acknowledgement import AcknowledgementTool, with_acknowledgement
from voice_agent.modules.screening.contracts import (
    CloseReason,
    FollowUp,
    Language,
    OpeningConfirmation,
    QuestionResolution,
)
from voice_agent.modules.screening.progression import QUESTION_ORDINALS
from voice_agent.modules.screening.session import (
    MAX_OFF_TOPIC_WARNINGS,
    Phase,
    SaveFailure,
    ScreeningSession,
)
from voice_agent.modules.screening_flows.nodes import (
    LANGUAGE_WORDING_LIMIT,
    NODE_INSTRUCTIONS,
    NODE_TOOLS,
    TOOL_SCHEMAS,
    AdvanceQuestion,
    Answer,
    AnswerLookup,
    ConfirmAnswer,
    ConfirmedExit,
    ContinueAnswer,
    DescribeProgress,
    DescribeScreening,
    ExplainProcess,
    IdentityCheck,
    LanguageChoice,
    LanguageReply,
    Node,
    OpeningCheck,
    OpeningExit,
    PolicyWarning,
    RevisitQuestion,
    SayCompany,
    ScreeningExit,
    ScreenReply,
    tool_parameters,
)
from voice_agent.modules.screening_flows.process import explain_process, screening_process_facts

logger = logging.getLogger(__name__)
MAX_GENERAL_QUESTIONS = 3
ACTIVE_ANSWER_CONTEXT_TURNS = 32
MAX_RECENT_REPLY_CHARS = 240
SCREENING_DURATION_TOKEN = "[screening_duration]"
REMAINING_TIME_TOKEN = "[remaining_time]"
QUESTION_NUMBER_TOKEN = "[question_number]"
QUESTION_COUNT_TOKEN = "[question_count]"
REMAINING_QUESTIONS_TOKEN = "[remaining_questions]"
type Result = ConsolidatedFunctionResult


def _complete_line(text: str | None) -> str | None:
    """Use a generated line only when the provider finished the sentence."""
    return text if text and text.endswith((".", "?", "!", "।")) else None


@dataclass(frozen=True, slots=True)
class VoiceActions:
    """The operations the conversation can request from its media pipeline."""

    say: Callable[[str], Awaitable[None]]
    change_language: Callable[[Language], Awaitable[None]]
    translate: Callable[[str, Language], Awaitable[str | None]]
    acknowledge: Callable[[int, AcknowledgementTool | None], Awaitable[None]]
    start: Callable[[], None]
    closed: Callable[[], None]
    remaining_seconds: Callable[[], float]


class Conversation:
    """Select only the tools and transitions valid for the current call node."""

    def __init__(
        self,
        flow: FlowManager,
        session: ScreeningSession,
        voice: VoiceActions,
        consume_action: Callable[[Node, str, Mapping[str, object]], bool],
    ) -> None:
        self.flow, self.session, self.voice = flow, session, voice
        self.consume_action = consume_action
        self._repair_guidance: tuple[int, str] | None = None
        self._recovered_questions: set[int] = set()
        self._non_answer_turns: set[int] = set()
        self._exit_return = Node.QUESTION
        self._general_return = Node.QUESTION
        self._follow_up_return = Node.QUESTION
        self._clarification: tuple[int, str] | None = None
        self._readback_turn: int | None = None
        self._lookup_rejected_turn: int | None = None
        self._lookup_evidence_turn: int | None = None
        self._rejected_progress_tools: dict[str, int] = {}
        self.goodbye_text: str | None = None
        self._general_questions = 0
        self._last_warning_wording: str | None = None
        self._last_language_wording: str | None = None
        self._last_screening_wording: str | None = None
        config = session.snapshot.config
        self._company_facts = [
            {"fact_number": number, "text": fact}
            for number, fact in enumerate(config.company_facts, start=1)
        ]
        call_time = session.attempt.answered_at or datetime.now(UTC)
        self._screening_data = {
            **config.model_dump(
                include={
                    "company",
                    "role_title",
                    "jd_summary",
                    "resume_summary",
                    "recruiter_instructions",
                    "joining_policy",
                    "duration_seconds",
                }
            ),
            "call_time_ist": call_time.astimezone(SCREENING_TIMEZONE).isoformat(timespec="seconds"),
            "source_language": session.snapshot.language,
        }
        flow.register_action("screening_say", self._say_action)
        flow.add_event_handler("on_node_entered", self._entered)

    async def _say_action(self, action: dict[str, str], _flow: FlowManager) -> None:
        await self.voice.say(action["text"])

    async def _entered(self, _flow: FlowManager, entered: NodeEntered) -> None:
        logger.info(
            "screening_flow_node",
            extra={
                "attempt_id": str(self.session.attempt.id),
                "node": entered.node,
                "previous_node": entered.previous_node,
                "action": entered.function,
                "turn": self.session.turn,
                "question_position": self.session.question.position
                if self.session.question and not self.session.in_opening
                else None,
            },
        )
        if entered.node == Node.CLOSE:
            self.voice.closed()

    def node(self, name: Node, speech: str = "", *, review_now: bool = False) -> NodeConfig:
        """Build a node whose first spoken line is selected by the validated handler."""
        config = NodeConfig(
            name=name.value,
            task_messages=[],
            functions=self._tools(name),
            respond_immediately=review_now,
        )
        if speech:
            config["pre_actions"] = [{"type": "screening_say", "text": speech}]
        return config

    async def initialize(self) -> None:
        """Start greeting as soon as the live media pipeline is ready."""
        await self.flow.initialize(self.node(Node.IDENTITY, self.session.greeting()))

    def state(self) -> dict[str, object]:
        """Refresh authoritative call and question state on each inference."""
        session = self.session
        node = self.flow.current_node
        data: dict[str, object] = {
            "active_node": node,
            "node_instructions": (
                NODE_INSTRUCTIONS.get(Node(node), "") + " "
                "Write a brief response to the latest caller turn. Use last_agent_reply "
                "to avoid repeating an acknowledgement or prompt they already heard."
            )
            if node
            else "",
            "last_agent_reply": (session.last_agent_reply or "")[:MAX_RECENT_REPLY_CHARS],
            "screening_process_facts": screening_process_facts(session),
            "last_language_wording": self._last_language_wording,
            **session.language_state(),
        }
        if session.phase in (Phase.WILLINGNESS, Phase.SCREENING):
            data["company_facts"] = self._company_facts
            data["general_questions_remaining"] = MAX_GENERAL_QUESTIONS - self._general_questions
            data["recruiter_confirmation_pending"] = session.recruiter_confirmation_pending
            data["last_warning_wording"] = self._last_warning_wording
            data["question_mix"] = session.question_mix()
            data["last_screening_wording"] = self._last_screening_wording
            data["screening_timing"] = {
                "duration_seconds": session.snapshot.config.duration_seconds,
                "duration_token": SCREENING_DURATION_TOKEN,
                "per_question_limit_seconds": None,
                "remaining_seconds": (
                    self._remaining_seconds() if session.screening_started_at is not None else None
                ),
                "remaining_token": (
                    REMAINING_TIME_TOKEN if session.screening_started_at is not None else None
                ),
            }
        if session.in_opening:
            data["opening_prompt_delivered"] = session.opening_prompt_delivered
        elif session.phase is Phase.SCREENING:
            question = session.question
            active_position = question.position if question else None
            revisit_targets = session.revisit_targets
            data["screening_data"] = self._screening_data
            data["service_progress"] = {
                **session.progress(
                    include_evidence=True,
                    exclude_evidence=self._non_answer_turns,
                    evidence_limit=ACTIVE_ANSWER_CONTEXT_TURNS,
                ),
                "answer_confirmation_heard": session.answer_confirmation_heard,
                "replying_to_follow_up": session.replying_to_follow_up,
                "revisit_targets": revisit_targets,
                "previous_question_position": max(
                    (position for position in revisit_targets if position < active_position),
                    default=None,
                )
                if active_position is not None
                else None,
                "questions_remaining_after_current": self._questions_after_current(),
                "remaining_time_seconds": self._remaining_seconds(),
            }
            data["non_answer_turns"] = sorted(self._non_answer_turns)
            data["answered_positions"] = sorted(session.confirmed)
            data["answer_readback_pending"] = self._readback_turn == session.turn
            data["answer_lookup_completed"] = session.reviewed_answer_this_turn
            data["answer_lookup_unavailable"] = (
                session.reviewed_answer_this_turn or self._lookup_rejected_turn == session.turn
            )
            if (
                self._clarification
                and session.question
                and self._clarification[0] == session.question.position
            ):
                data["last_question_clarification"] = self._clarification[1]
            data["stop_confirmation_pending"] = session.stop_confirmation_pending
        if self._repair_guidance and self._repair_guidance[0] == session.turn:
            data["action_recovery"] = self._repair_guidance[1]
            data["rejected_progress_tools"] = [
                name for name, turn in self._rejected_progress_tools.items() if turn == session.turn
            ]
        self.flow.state.update(data)
        return data

    async def resume_after_turn(self) -> bool:
        """Return from a transient node before deciding how to use the caller's new reply."""
        if self.flow.current_node == Node.FOLLOW_UP:
            await self.flow.set_node_from_config(self.node(self._follow_up_return, review_now=True))
            return True
        if self.flow.current_node == Node.GUARD:
            previous = Node(self.flow.state.pop("guard_return", Node.QUESTION))
            await self.flow.set_node_from_config(self.node(previous, review_now=True))
            return True
        if self.flow.current_node == Node.GENERAL and self.session.phase is Phase.SCREENING:
            await self.flow.set_node_from_config(self.node(self._general_return, review_now=True))
            return True
        return False

    async def close(self, reason: CloseReason) -> None:
        """Transition on a backend-owned deadline or media event."""
        if self.session.request_close(reason):
            await self.flow.set_node_from_config(self.node(Node.CLOSE))

    def _closing(self, reason: CloseReason, farewell: str | None = None) -> Result:
        if self.session.request_close(reason):
            self.goodbye_text = _complete_line(farewell)
            return {"ok": True}, self.node(Node.CLOSE)
        return {"ok": False}, NO_RESPONSE

    def _reply(self) -> bool:
        return self.session.reply_to_caller(during_opening=self.session.in_opening)

    def _say_at(self, node: Node, speech: str) -> Result:
        return {"ok": True}, self.node(node, speech)

    def _log_action(self, event: str, **details: object) -> None:
        question = self.session.question
        logger.info(
            event,
            extra={
                "attempt_id": str(self.session.attempt.id),
                "question_position": question.position
                if question and not self.session.in_opening
                else None,
                "turn": self.session.turn,
                **details,
            },
        )

    async def _track_tool[T](
        self, work: Awaitable[T], tool: AcknowledgementTool | None = None
    ) -> T:
        turn = self.session.turn
        self.session.tool_pending = True
        try:
            return await with_acknowledgement(work, lambda: self.voice.acknowledge(turn, tool))
        finally:
            self.session.tool_pending = False

    async def _repair(self, message: str, *, fallback: str | None = None) -> Result:
        session = self.session
        self._log_action("screening_action_rejected", reason=message)
        if self._repair_guidance is None or self._repair_guidance[0] != session.turn:
            self._repair_guidance = (session.turn, message)
            return {"ok": False, "guidance": message}, None
        if session.in_opening:
            return await self._repeat_opening(FlowArgs())
        if fallback is not None:
            if self._reply():
                await self.voice.say(fallback)
            return {"ok": False}, NO_RESPONSE
        question = session.question
        if question and question.position not in self._recovered_questions and self._reply():
            self._recovered_questions.add(question.position)
            await self.voice.say(
                "आप इसी सवाल पर रहना चाहेंगे या आगे बढ़ना चाहेंगे?"
                if session.hindi
                else "Would you like to stay with this question or move on?"
            )
            return {"ok": True}, NO_RESPONSE
        session.response_pending = False
        return {"ok": False}, NO_RESPONSE

    async def _localize(self, text: str, language: Language | None = None) -> str | None:
        session = self.session
        language = language or session.language
        if existing := session.spoken_text(text, language):
            return existing
        if translated := await self._track_tool(self.voice.translate(text, language)):
            session.translations[(language, text)] = translated
            return translated
        return None

    async def _question(
        self, prefix: str = "", *, number: bool = False, farewell: str | None = None
    ) -> Result:
        session = self.session
        question = session.question
        if question is None:
            return self._closing(CloseReason.FINISHED, farewell)
        text = await self._localize(question.prompt_text)
        if text is None:
            return self._closing(CloseReason.LANGUAGE_UNAVAILABLE)
        if session.introduce_question(question.position) and number:
            ordinal = (
                f"सवाल नंबर {question.position} है।"
                if session.hindi
                else f"Here's the {QUESTION_ORDINALS[question.position - 1]} question."
            )
            prefix = f"{prefix} {ordinal}".strip()
        return self._say_at(Node.QUESTION, f"{prefix} {text}".strip())

    async def _confirm_identity(self, args: FlowArgs) -> Result:
        action = IdentityCheck.model_validate(args)
        if not self.session.confirm_opening(OpeningConfirmation(gate="identity")):
            return await self._repeat_opening(args)
        if self.session.attempt.attempt_kind == "reconnect":
            continuation = (
                "हमारी पिछली कॉल बीच में कट गई थी। आइए वहीं से जारी रखते हैं।"
                if self.session.hindi
                else "Our previous call was interrupted. Let's continue where we left off."
            )
            return self._say_at(Node.CONSENT, f"{continuation} {self.session.consent_prompt()}")
        acknowledgement = _complete_line(action.acknowledgement) or (
            "जी, पुष्टि के लिए धन्यवाद।" if self.session.hindi else "Great, thanks for confirming."
        )
        self.session.set_opening_company_questions(True)
        invitation = _complete_line(action.general_intro)
        if invitation and acknowledgement.casefold() in invitation.casefold():
            invitation = None
        invitation = invitation or (
            "शुरू करने से पहले स्क्रीनिंग के बारे में कुछ पूछना चाहें तो पूछ सकते हैं।"
            if self.session.hindi
            else "Before we start, you can ask me anything you'd like to know about the screening."
        )
        return self._say_at(Node.GENERAL, f"{acknowledgement} {invitation}")

    async def offer_consent_after_pause(self) -> bool:
        """Advance the optional opening Q&A once the caller is quiet."""
        session = self.session
        if self.flow.current_node != Node.GENERAL or session.phase is not Phase.WILLINGNESS:
            return False
        session.set_opening_company_questions(False)
        await self.flow.set_node_from_config(self.node(Node.CONSENT, session.consent_prompt()))
        return True

    async def _accept_screening(self, args: FlowArgs) -> Result:
        action = OpeningCheck.model_validate(args)
        if not self.session.confirm_opening(OpeningConfirmation(gate="willingness")):
            return await self._repeat_opening(args)
        self.voice.start()
        if self.session.resolved:
            return await self._question(number=True)
        return await self._question(_complete_line(action.acknowledgement) or "", number=True)

    async def _repeat_opening(self, _args: FlowArgs) -> Result:
        if self._reply():
            await self.voice.say(self.session.opening_prompt())
        return {"ok": True}, NO_RESPONSE

    async def _describe_screening(self, args: FlowArgs) -> Result:
        action = DescribeScreening.model_validate(args)
        reply = action.wording
        use_remaining_time = REMAINING_TIME_TOKEN in reply
        if use_remaining_time and self.session.screening_started_at is None:
            return await self._repair(
                "The timer has not started. Use [screening_duration] for the total time."
            )
        if (
            action.topic != "format"
            and SCREENING_DURATION_TOKEN not in reply
            and not use_remaining_time
        ):
            return await self._repair(
                "Use [screening_duration] for total time, or [remaining_time] once started. "
                "The service fills in these values."
            )
        reply = reply.replace(
            SCREENING_DURATION_TOKEN,
            self._duration_words(self.session.snapshot.config.duration_seconds),
        )
        if use_remaining_time:
            reply = reply.replace(
                REMAINING_TIME_TOKEN, self._duration_words(self._remaining_seconds())
            )
        previous = self._last_screening_wording
        if (
            previous
            and reply.casefold().split() == previous.casefold().split()
            and (self._repair_guidance is None or self._repair_guidance[0] != self.session.turn)
        ):
            return await self._repair(
                "Answer the specific format or timing question in new words. Keep the same facts, "
                "and only mention timing if the caller asks about it."
            )
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        self._last_screening_wording = reply
        if self.flow.current_node == Node.CONSENT and not self.session.opening_prompt_delivered:
            reply = f"{reply} {self.session.consent_prompt()}"
        self._log_action("screening_logistics_explained", topic=action.topic)
        await self.voice.say(reply)
        return {"ok": True}, NO_RESPONSE

    async def _explain_process(self, args: FlowArgs) -> Result:
        action = ExplainProcess.model_validate(args)
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        session = self.session
        reply = explain_process(session, action)
        node = self.flow.current_node
        if node == Node.CONSENT:
            if session.opening_prompt_delivered:
                prompt = (
                    "क्या आप आगे बढ़ना चाहेंगे?" if session.hindi else "Are you comfortable continuing?"
                )
            else:
                prompt = session.consent_prompt()
            reply = f"{reply} {prompt}"
        elif node == Node.STOP:
            reply = f"{reply} {session.stop_confirmation_prompt()}"
        elif node == Node.RECRUITER:
            reply = f"{reply} {session.recruiter_confirmation_prompt()}"
        self._log_action("screening_process_explained", reason=action.topic)
        await self.voice.say(reply)
        return {"ok": True}, NO_RESPONSE

    async def _company(self, args: FlowArgs) -> Result:
        action = SayCompany.model_validate(args)
        session = self.session
        if session.phase is not Phase.WILLINGNESS or not self._reply():
            return {"ok": False}, NO_RESPONSE
        if action.caller_has_question and not self._allow_general_question():
            return self._opening_general_reply("", action.refocus)
        if self._general_questions >= MAX_GENERAL_QUESTIONS and not action.caller_has_question:
            return self._opening_general_reply("", action.refocus)
        session.set_opening_company_questions(True)
        text = await self._general_company_reply(action)
        return self._opening_general_reply(text, action.refocus)

    def _allow_general_question(self) -> bool:
        if self._general_questions >= MAX_GENERAL_QUESTIONS:
            self._log_action("screening_general_question_redirected")
            return False
        self._general_questions += 1
        self._log_action(
            "screening_general_question_answered", general_question_count=self._general_questions
        )
        return True

    def _general_redirect(self) -> str:
        return (
            "चलिए, अब स्क्रीनिंग पर लौटते हैं।"
            if self.session.hindi
            else "Now let's move on to the screening."
            if self.session.in_opening
            else "Let's get back to the screening."
        )

    def _opening_general_reply(self, text: str, refocus: str | None = None) -> Result:
        if self._general_questions < MAX_GENERAL_QUESTIONS:
            return self._say_at(Node.GENERAL, text)
        self.session.set_opening_company_questions(False)
        prefix = " ".join(part for part in (text, refocus or self._general_redirect()) if part)
        return self._say_at(Node.CONSENT, f"{prefix} {self.session.consent_prompt()}")

    async def _general_company_reply(self, action: SayCompany) -> str:
        if not action.caller_has_question:
            return "जी, पूछिए।" if self.session.hindi else "Of course, go ahead."
        return await self._company_fact(action.fact_number)

    async def _company_fact(self, number: int) -> str:
        session = self.session
        facts = session.snapshot.config.company_facts
        if not facts:
            return (
                "फिलहाल हमारे पास कंपनी के बारे में यह जानकारी नहीं है।"
                if session.hindi
                else "We don't have that company information available right now."
            )
        if 1 <= number <= len(facts) and (text := await self._localize(facts[number - 1])):
            return text
        return (
            "मेरे पास इसकी जानकारी नहीं है। कृपया अपने रिक्रूटर से पूछें।"
            if session.hindi
            else "I don't have that information here. Please check with your recruiter."
        )

    async def _return_to_consent(self, _args: FlowArgs) -> Result:
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        self.session.set_opening_company_questions(False)
        return self._say_at(Node.CONSENT, self.session.consent_prompt())

    async def _language(self, args: FlowArgs) -> Result:
        action = LanguageChoice.model_validate(args)
        choice = action.requested_language
        session = self.session
        turn = session.turn
        outcome: LanguageReply
        if choice == "options":
            outcome = "options"
        elif choice == session.language:
            outcome = "already_active"
        elif choice == "unsupported" or choice not in session.allowed_languages:
            outcome = "unavailable"
        else:
            question = session.question if session.phase is not Phase.IDENTITY else None
            translation = await self._localize(question.prompt_text, choice) if question else True
            outcome = "switched" if translation else "unavailable"
        if turn != session.turn or session.end_reason is not None or session.caller_speaking:
            return {"ok": False}, NO_RESPONSE
        temporary = outcome == "unavailable" and choice in session.allowed_languages
        matches = action.reply_for == outcome or {action.reply_for, outcome} <= {
            "options",
            "unavailable",
        }
        wording = None
        if matches and not temporary:
            hindi = choice == "hi-IN" if outcome == "switched" else session.hindi
            wording = self._language_wording(
                action.wording, switched=outcome == "switched", hindi=hindi
            )
        previous = self._last_language_wording
        if wording and previous and wording.casefold().split() == previous.casefold().split():
            if self._repair_guidance is None or self._repair_guidance[0] != turn:
                return await self._repair(
                    "Say the language decision in different words from last_language_wording. "
                    "Answer the caller's latest wording and keep the reply to one sentence."
                )
            wording = None
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        self._log_action(
            "screening_language_request",
            requested_language=choice,
            active_language=session.language,
            accepted=outcome in {"already_active", "switched"},
            outcome=outcome,
            proposed_outcome=action.reply_for,
            model_wording=wording is not None,
        )
        if outcome == "switched" and choice in ("en-IN", "hi-IN"):
            await self.voice.change_language(choice)
            session.language = choice
            wording = wording or (
                "हाँ, हम हिंदी में जारी रख सकते हैं।"
                if session.hindi
                else "Yes, we can continue in English."
            )
            self._last_language_wording = wording
            if session.in_opening:
                await self.voice.say(f"{wording} {session.opening_prompt()}")
                return {"ok": True}, NO_RESPONSE
            return await self._question(wording)
        if outcome == "already_active":
            fallback = (
                "हम हिंदी में बात कर रहे हैं।" if session.hindi else "We're already speaking in English."
            )
        else:
            fallback = self._language_options(temporary=temporary)
        self._last_language_wording = wording or fallback
        await self.voice.say(self._last_language_wording)
        return {"ok": True}, NO_RESPONSE

    @staticmethod
    def _language_wording(text: str, *, switched: bool, hindi: bool) -> str | None:
        if switched:
            for index, char in enumerate(text):
                if char in ".?!।":
                    return text[: index + 1]
        if _complete_line(text):
            return text
        if len(text) == LANGUAGE_WORDING_LIMIT:
            return None
        return f"{text}{'।' if hindi else '.'}"

    def _language_options(self, *, temporary: bool) -> str:
        session = self.session
        if temporary:
            return (
                "अभी भाषा बदलने में दिक्कत है। हम हिंदी में जारी रख सकते हैं।"
                if session.hindi
                else "I couldn't switch languages just now. We can continue in English."
            )
        if len(session.allowed_languages) == 1:
            return (
                "यह स्क्रीनिंग सिर्फ़ हिंदी में है।"
                if session.hindi
                else "This screening is in English only."
            )
        return (
            "हम हिंदी या अंग्रेज़ी में बात कर सकते हैं।"
            if session.hindi
            else "We can continue in English or Hindi."
        )

    async def _opening_exit(self, args: FlowArgs) -> Result:
        action = OpeningExit.model_validate(args)
        reason = CloseReason(action.reason)
        return self._closing(reason, action.farewell if reason is CloseReason.DECLINED else None)

    async def _screening_exit(self, args: FlowArgs) -> Result:
        action = ScreeningExit.model_validate(args)
        return self._closing(CloseReason(action.reason))

    async def _withdraw(self, _args: FlowArgs) -> Result:
        reason = CloseReason.DECLINED if self.session.in_opening else CloseReason.CONSENT_WITHDRAWN
        return self._closing(reason)

    async def _ask_follow_up(self, args: FlowArgs) -> Result:
        action = FollowUp.model_validate(args)
        session = self.session
        if not session.question_presented and self._reply():
            return await self._question()
        previous = session.current_follow_up
        if previous and action.prompt.casefold().split() == previous.casefold().split():
            return await self._repair(
                "Ask for a different missing detail based on what the candidate just said."
            )
        if not session.request_follow_up(action):
            return await self._repair("Use the active question and its remaining follow-up budget.")
        self._log_action("screening_followup_asked")
        self._follow_up_return = Node.QUESTION
        return self._say_at(Node.FOLLOW_UP, action.prompt)

    def _answer_prompt(self) -> str:
        return (
            "जी, क्या आप इस सवाल के जवाब में कुछ और जोड़ना चाहेंगे?"
            if self.session.hindi
            else "Would you like to add anything to this question?"
        )

    async def _resolve(self, args: FlowArgs) -> Result:
        session = self.session
        legacy_intent = args.get("completion_intent")
        if legacy_intent == "move_next":
            return await self._repair("Use advance_question for an explicit request to move on.")
        if legacy_intent == "nothing_else":
            return await self._repair(
                "Use confirm_answer and quote the caller's refusal to add more."
            )
        # Older frozen prompts could send a reference or transition with the invitation.
        action = Answer.model_validate(
            {
                key: value
                for key, value in args.items()
                if key not in {"evidence_turn", "completion_intent", "transition", "farewell"}
            }
        )
        if session.question is None or action.position != session.question.position:
            return await self._repair("Resolve the active question only.")
        if not session.question_presented:
            return await self._question() if self._reply() else ({"ok": False}, NO_RESPONSE)
        if action.status == "skipped":
            return await self._repair(
                "Use skip_question only if the current caller explicitly asked to skip."
            )
        if (
            action.status == "insufficient"
            and session.remaining_follow_ups(action.position) > 0
            and not session.awaiting_answer_completion
        ):
            wording = action.follow_up
            if wording and wording.endswith("?"):
                return await self._ask_follow_up(FlowArgs(position=action.position, prompt=wording))
            return await self._repair(
                "Write one neutral follow-up about a missing detail before advancing."
            )
        if action.status == "answered" and not session.answer_evidence(self._non_answer_turns):
            return await self._repair(
                "No answer has been captured for this question. If they asked to advance, "
                "use skip_question. Otherwise, let them answer the active question."
            )
        if session.answer_confirmation_heard and not action.acknowledgement:
            return await self._repair(
                "If the candidate declined to add details, use confirm_answer. If they gave "
                "an addition, ask whether they want to add anything else."
            )
        invitation = action.acknowledgement
        if not invitation or not invitation.endswith("?"):
            return await self._repair(
                "Supply a short, natural question in acknowledgement inviting any final detail."
            )
        previous_invitation = session.answer_addition_prompt
        if (
            session.answer_confirmation_heard
            and previous_invitation
            and invitation.casefold().split() == previous_invitation.casefold().split()
        ):
            return await self._repair(
                "Acknowledge the latest addition and use fresh wording for the follow-up."
            )
        return self._invite_additions(invitation)

    def _invite_additions(self, prompt: str) -> Result:
        if self.session.invite_additions(prompt):
            return self._say_at(Node.COMPLETION, prompt)
        return {"ok": False}, NO_RESPONSE

    async def _skip_question(self, _args: FlowArgs) -> Result:
        question = self.session.question
        if question is None or not self.session.question_presented:
            return await self._repair("Wait until the active question has been presented.")
        return await self._save_answer(
            QuestionResolution(position=question.position, status="skipped")
        )

    async def _advance_question(self, args: FlowArgs) -> Result:
        action = AdvanceQuestion.model_validate(args)
        session = self.session
        question = session.question
        turns = session.answer_evidence()
        if (
            question is None
            or action.position != question.position
            or not turns
            or action.request.casefold() not in turns[-1].turn_text.casefold()
        ):
            self._rejected_progress_tools["advance_question"] = session.turn
            return await self._repair(
                "Advance only on an explicit request. If they finished a partial answer, use "
                "ask_follow_up or resolve_answer with insufficient and a neutral follow_up. "
                "If they finished a usable answer, invite additions."
            )
        return await self._save_answer(
            QuestionResolution(position=question.position, status=action.status),
            transition=action.transition,
            farewell=action.farewell,
        )

    async def _confirm_answer(self, args: FlowArgs) -> Result:
        action = ConfirmAnswer.model_validate(args)
        session = self.session
        if session.question is None or session.question.position != action.position:
            return await self._repair("Confirm the active question only.")
        if not session.answer_confirmation_heard:
            if invitation := session.answer_addition_prompt:
                return self._invite_additions(invitation)
            return await self._repair("First ask whether the candidate wants to add anything.")
        latest = self.flow.state.get("latest_caller_turn")
        if not isinstance(latest, str) or action.request.casefold() not in latest.casefold():
            self._rejected_progress_tools["confirm_answer"] = session.turn
            return await self._repair(
                "Quote the words declining the invitation. If the caller added substantive detail, "
                "use resolve_answer to renew the invitation."
            )
        if action.status == "answered" and not session.answer_evidence(self._non_answer_turns):
            return await self._repair(
                "Confirm an answer only when candidate evidence was captured."
            )
        return await self._save_answer(
            QuestionResolution(position=action.position, status=action.status),
            transition=action.transition,
            farewell=action.farewell,
        )

    async def _continue_answer(self, args: FlowArgs) -> Result:
        action = ContinueAnswer.model_validate(args)
        session = self.session
        if not session.continue_answer():
            return {"ok": False}, NO_RESPONSE
        session.response_pending = False
        if self.flow.current_node != Node.QUESTION:
            return self._say_at(Node.QUESTION, action.acknowledgement or "")
        if action.acknowledgement:
            await self.voice.say(action.acknowledgement)
        return {"ok": True}, NO_RESPONSE

    async def _save_answer(
        self,
        decision: QuestionResolution,
        *,
        transition: str | None = None,
        farewell: str | None = None,
    ) -> Result:
        """Persist evidence before choosing the next unanswered question or closing."""
        session = self.session
        started = monotonic()
        try:
            failure = await self._track_tool(
                session.resolve(decision, exclude_evidence=self._non_answer_turns),
                "resolve_screening_question",
            )
        except DatabaseError:
            failure = SaveFailure.DATABASE_UNAVAILABLE
        self._log_action(
            "screening_progress_rejected" if failure else "screening_progress_recorded",
            question_position=decision.position,
            current_position=session.question.position if session.question else None,
            resolved_count=len(session.resolved),
            resolution=decision.status,
            latency_ms=round((monotonic() - started) * 1000),
            reason=failure.value if failure else None,
        )
        if failure is SaveFailure.DATABASE_UNAVAILABLE:
            return await self._repair(
                "Answer progress could not be saved. Keep the same question open."
            )
        if failure:
            return {"ok": False, "reason": failure.value}, NO_RESPONSE
        prefix = (
            self.session.skip_notice()
            if decision.status == "skipped"
            else _complete_line(transition) or ""
        )
        return await self._question(prefix, number=True, farewell=farewell)

    async def _lookup(self, args: FlowArgs) -> Result:
        session = self.session
        request = args.get("request")
        latest = self.flow.state.get("latest_caller_turn")
        if (
            not isinstance(request, str)
            or not request.strip()
            or not isinstance(latest, str)
            or request.casefold() not in latest.casefold()
        ):
            self._lookup_rejected_turn = session.turn
            return await self._repair(
                "Use a lookup only for a direct request to check or hear an answer. If they "
                "added detail to the current answer, use resolve_answer to renew the invitation."
            )
        action = AnswerLookup.model_validate(args)
        if not action.read_back and not _complete_line(action.acknowledgement):
            return await self._repair(
                "For a capture check, supply a short acknowledgement to use only if verified."
            )
        position = action.position or (session.question.position if session.question else None)
        if position is None:
            return {"ok": False}, NO_RESPONSE
        if (
            session.question
            and position == session.question.position
            and not session.question_presented
        ):
            return await self._question() if self._reply() else ({"ok": False}, NO_RESPONSE)
        turn = session.turn
        try:
            answer = await self._track_tool(
                session.review_answer(position, exclude_evidence=self._non_answer_turns)
            )
        except DatabaseError:
            answer = None
        if turn != session.turn or session.end_reason is not None:
            return {"ok": False}, NO_RESPONSE
        if answer is None:
            return await self._repair(
                "Check the spoken question or revisit an earlier unanswered one."
            )
        if answer["candidate_evidence"]:
            self._lookup_evidence_turn = turn
        if action.read_back:
            if not answer["candidate_evidence"]:
                if self._reply():
                    await self.voice.say(
                        "इस सवाल का जवाब अभी मेरे पास नहीं है।"
                        if session.hindi
                        else "I don't have an answer to read back for that question yet."
                    )
                return {"ok": False}, NO_RESPONSE
            self._readback_turn = session.turn
            return {"ok": True, "answer": answer, "next_action": "read_back_answer"}, None
        if answer["status"] == "answered" and self._reply():
            if action.acknowledgement:
                await self.voice.say(action.acknowledgement)
            return {"ok": True}, NO_RESPONSE
        return {
            "ok": True,
            "answer": answer,
            "guidance": "Use this evidence to decide the candidate's request. If they said "
            "their answer is complete, invite additions, or honor an explicit request "
            "to go to the next question.",
        }, None

    def _questions_after_current(self) -> int:
        session = self.session
        if (current := session.question) is None:
            return 0
        return sum(
            question.position != current.position and question.position not in session.resolved
            for question in session.snapshot.questions
        )

    def _remaining_seconds(self) -> int:
        return max(0, ceil(self.voice.remaining_seconds()))

    def _duration_words(self, duration_seconds: int) -> str:
        minutes, seconds = divmod(duration_seconds, SECONDS_PER_MINUTE)
        if self.session.hindi:
            if not minutes:
                return f"{seconds} सेकंड"
            return f"{minutes} मिनट और {seconds} सेकंड" if seconds else f"{minutes} मिनट"
        parts = []
        if minutes:
            parts.append(f"{minutes} {'minute' if minutes == 1 else 'minutes'}")
        if seconds or not parts:
            parts.append(f"{seconds} {'second' if seconds == 1 else 'seconds'}")
        return " and ".join(parts)

    async def _describe_progress(self, args: FlowArgs) -> Result:
        action = DescribeProgress.model_validate(args)
        session = self.session
        if (question := session.question) is None:
            return {"ok": False}, NO_RESPONSE
        reply = action.wording
        values = {
            QUESTION_NUMBER_TOKEN: str(question.position),
            QUESTION_COUNT_TOKEN: str(len(session.snapshot.questions)),
            REMAINING_QUESTIONS_TOKEN: str(self._questions_after_current()),
            SCREENING_DURATION_TOKEN: self._duration_words(
                session.snapshot.config.duration_seconds
            ),
            REMAINING_TIME_TOKEN: self._duration_words(self._remaining_seconds()),
        }
        for token, value in values.items():
            reply = reply.replace(token, value)
        previous = session.last_agent_reply
        if previous and reply.casefold().split() == previous.casefold().split():
            return await self._repair(
                "Answer each part of the latest progress request in fresh words. "
                "If asked how many are left, give questions_remaining_after_current."
            )
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        await self.voice.say(reply)
        return {"ok": True}, NO_RESPONSE

    async def _revisit(self, args: FlowArgs) -> Result:
        session = self.session
        current = session.question
        position = current.position if current else None
        try:
            action = RevisitQuestion.model_validate(args)
        except ValidationError:
            return await self._repair_revisit()
        target = action.position
        acknowledgement = _complete_line(action.acknowledgement)
        invite_only = target in session.confirmed and not action.repeat_question
        if invite_only and not acknowledgement:
            return await self._repair("Write a brief invitation to add to the earlier answer.")
        if (
            target not in session.revisit_targets
            or await session.revisit(target, allow_addition=True) is None
        ):
            return await self._repair_revisit(target)

        self._log_action(
            "screening_question_revisited", question_position=position, target_position=target
        )
        if invite_only and acknowledgement:
            return self._say_at(Node.QUESTION, acknowledgement)
        return await self._question(acknowledgement or "")

    async def _repair_revisit(self, target: int | None = None) -> Result:
        self._log_action("screening_revisit_rejected", target_position=target)
        return await self._repair(
            "Use the latest request and recent caller turns to choose the intended destination "
            "from service_progress.revisit_targets. If they are asking where they are, use "
            "describe_progress. If the destination is unclear, use reply_to_question with "
            "clarify_navigation and write a brief question.",
            fallback=(
                "आप किस सवाल पर वापस जाना चाहेंगे?"
                if self.session.hindi
                else "Which question would you like to go back to?"
            ),
        )

    async def _screen_reply(self, args: FlowArgs) -> Result:
        action = ScreenReply.model_validate(args)
        session = self.session
        if self._readback_turn == session.turn and action.intent != "read_back_answer":
            return await self._repair("Read back only the answer returned by check_answer.")
        if action.intent == "read_back_answer":
            if self._lookup_evidence_turn != session.turn or not action.wording:
                return await self._repair("Look up the requested answer before reading it back.")
            if self._reply():
                self._readback_turn = None
                await self.voice.say(action.wording)
            return {"ok": True}, NO_RESPONSE
        if (
            action.intent in {"clarify", "clarify_navigation", "decline_hint"}
            and not action.wording
        ):
            return await self._repair("Write a short reply that addresses the caller's request.")
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        if action.intent == "clarify" and action.wording:
            self._log_action("screening_question_clarified")
            if session.question:
                self._clarification = (session.question.position, action.wording)
            if session.question_presented:
                self._follow_up_return = (
                    Node.COMPLETION if session.awaiting_answer_completion else Node.QUESTION
                )
                return self._say_at(Node.FOLLOW_UP, action.wording)
            return await self._question(action.wording)
        elif action.intent == "decline_hint" and action.wording:
            self._log_action("screening_hint_declined")
            await self.voice.say(action.wording)
        elif action.intent == "clarify_navigation" and action.wording:
            await self.voice.say(action.wording)
        elif action.intent == "repeat_follow_up" and session.current_follow_up:
            await self.voice.say(session.current_follow_up)
        else:
            return await self._question()
        return {"ok": True}, NO_RESPONSE

    def _exclude_current_evidence(self) -> None:
        if (sequence := self.session.latest_question_turn) is not None:
            self._non_answer_turns.add(sequence)

    async def _screen_company(self, args: FlowArgs) -> Result:
        action = SayCompany.model_validate(args)
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        session = self.session
        turn = session.turn
        can_answer = (
            self._allow_general_question()
            if action.caller_has_question
            else self._general_questions < MAX_GENERAL_QUESTIONS
        )
        self._general_return = (
            Node.COMPLETION if session.awaiting_answer_completion else Node.QUESTION
        )
        if can_answer:
            text = await self._general_company_reply(action)
            if not action.caller_has_question:
                return self._say_at(Node.GENERAL, text)
        else:
            text = action.refocus or self._general_redirect()
        if turn != session.turn or session.caller_speaking:
            return {"ok": False}, NO_RESPONSE
        question = session.question
        reminder: str | None
        if session.answer_addition_prompt:
            reminder = session.answer_addition_prompt
        elif session.current_follow_up:
            reminder = session.current_follow_up
        else:
            reminder = await self._localize(question.prompt_text) if question else None
        if turn != session.turn or session.caller_speaking:
            return {"ok": False}, NO_RESPONSE
        return self._say_at(Node.GENERAL, f"{text} {reminder or ''}".strip())

    async def _warn(self, args: FlowArgs) -> Result:
        action = PolicyWarning.model_validate(args)
        reason = action.reason
        session = self.session
        count = session.off_topic_warning()
        if count is None:
            return {"ok": False}, NO_RESPONSE
        self._log_action("screening_off_topic_warning", warning_count=count, reason=reason)
        if count == MAX_OFF_TOPIC_WARNINGS:
            return self._closing(CloseReason.OFF_TOPIC_LIMIT)
        self.flow.state["guard_return"] = self.flow.current_node or Node.QUESTION.value
        if reason == "coaching":
            text = (
                "अपना जवाब अपने शब्दों में बताइए।"
                if session.hindi
                else "I'd like to hear your own answer in your own words."
            )
        else:
            text = (
                "कृपया बात स्क्रीनिंग तक रखें। ऐसा जारी रहा तो मुझे कॉल समाप्त करनी होगी।"
                if session.hindi
                else "Please keep our conversation on the screening. "
                "If this continues, I'll have to end the call."
            )
        wording = _complete_line(action.wording)
        spoken = wording if wording and wording != self._last_warning_wording else text
        self._last_warning_wording = spoken
        return self._say_at(Node.GUARD, spoken)

    async def _request_stop(self, _args: FlowArgs) -> Result:
        if self._reply():
            if self.flow.current_node and self.flow.current_node != Node.STOP:
                self._exit_return = Node(self.flow.current_node)
            return self._say_at(Node.STOP, self.session.stop_confirmation_prompt())
        return {"ok": False}, NO_RESPONSE

    async def _request_recruiter(self, _args: FlowArgs) -> Result:
        if self._reply():
            if self.flow.current_node and self.flow.current_node != Node.RECRUITER:
                self._exit_return = Node(self.flow.current_node)
            return self._say_at(Node.RECRUITER, self.session.recruiter_confirmation_prompt())
        return {"ok": False}, NO_RESPONSE

    async def _confirm_exit(self, args: FlowArgs) -> Result:
        decision = ConfirmedExit.model_validate(args)
        session = self.session
        if self.flow.current_node == Node.STOP:
            confirmed, reason = session.stop_confirmation_pending, CloseReason.CANDIDATE_ENDED
        else:
            confirmed, reason = session.recruiter_confirmation_pending, CloseReason.RECRUITER
        if not confirmed or decision.confirmed is None:
            return await (
                self._request_stop(args)
                if reason is CloseReason.CANDIDATE_ENDED
                else self._request_recruiter(args)
            )
        if not decision.confirmed and self._exit_return is Node.COMPLETION:
            wording = self._answer_prompt()
            if session.invite_additions(wording):
                return self._say_at(Node.COMPLETION, wording)
        if not self._reply():
            return {"ok": False}, NO_RESPONSE
        if decision.confirmed:
            return self._closing(
                reason, decision.farewell if reason is CloseReason.CANDIDATE_ENDED else None
            )
        if session.in_opening:
            return self._say_at(self._exit_return, session.opening_prompt())
        return await self._question()

    def _tools(self, node: Node) -> list[FlowsFunctionSchema | FlowsDirectFunction]:
        handlers = {
            "confirm_identity": self._confirm_identity,
            "accept_screening": self._accept_screening,
            "repeat_opening": self._repeat_opening,
            "describe_screening": self._describe_screening,
            "explain_screening_process": self._explain_process,
            "answer_company_question": (
                self._screen_company if node in (Node.QUESTION, Node.COMPLETION) else self._company
            ),
            "return_to_consent": self._return_to_consent,
            "leave_before_start": self._opening_exit,
            "leave_screening": self._screening_exit,
            "select_language": self._language,
            "withdraw_consent": self._withdraw,
            "policy_warning": self._warn,
            "resolve_answer": self._resolve,
            "confirm_answer": self._confirm_answer,
            "skip_question": self._skip_question,
            "advance_question": self._advance_question,
            "continue_answer": self._continue_answer,
            "ask_follow_up": self._ask_follow_up,
            "check_answer": self._lookup,
            "describe_progress": self._describe_progress,
            "revisit_question": self._revisit,
            "reply_to_question": self._screen_reply,
            "request_stop": self._request_stop,
            "request_recruiter": self._request_recruiter,
            "confirm_exit": self._confirm_exit,
        }

        def bind(name: str) -> FlowsFunctionSchema:
            handle = handlers[name]
            contract, description = TOOL_SCHEMAS[name]
            properties, required = tool_parameters(contract)

            async def invoke(args: FlowArgs) -> Result:
                if self._readback_turn == self.session.turn and name not in {
                    "reply_to_question",
                    "withdraw_consent",
                    "request_stop",
                    "leave_screening",
                }:
                    return await self._repair(
                        "Use reply_to_question with read_back_answer for this turn."
                    )
                if name in {
                    "reply_to_question",
                    "describe_screening",
                    "describe_progress",
                    "revisit_question",
                    "policy_warning",
                    "explain_screening_process",
                    "answer_company_question",
                    "select_language",
                }:
                    self._exclude_current_evidence()
                try:
                    return await handle(args)
                except ValidationError:
                    return await self._repair(
                        "Use the published tool fields and the recorded answer evidence.",
                    )

            async def execute(args: FlowArgs, flow: FlowManager) -> Result:
                if flow.current_node != node or self.session.end_reason is not None:
                    return {"ok": False, "reason": "stale_node"}, NO_RESPONSE
                if not self.consume_action(node, name, args):
                    return {"ok": False, "reason": "superseded_action"}, NO_RESPONSE
                self._log_action("screening_flow_tool_called", node=node.value, action=name)
                with observe(
                    f"voice.tool.{name}",
                    as_type="tool",
                    input_fields={
                        "node": node.value,
                        "turn": self.session.turn,
                        "argument_fields": sorted(properties.keys() & args.keys()),
                        "arguments": {
                            field: args[field]
                            for field in properties.keys() & args.keys()
                            if type(args[field]) in {int, bool}
                        },
                    },
                ) as observation:
                    result, transition = await invoke(args)
                    accepted = isinstance(result, dict) and result.get("ok") is True
                    next_node = transition.get("name") if isinstance(transition, dict) else None
                    annotate(observation, output={"ok": accepted, "next_node": next_node})
                    self._log_action(
                        "screening_flow_tool_result",
                        node=node.value,
                        action=name,
                        accepted=accepted,
                        next_node=next_node,
                    )
                    return result, transition

            return FlowsFunctionSchema(
                name,
                description,
                properties,
                required,
                execute,
                cancel_on_interruption=name in {"check_answer", "select_language"},
            )

        return [bind(name) for name in NODE_TOOLS.get(node, ())]
