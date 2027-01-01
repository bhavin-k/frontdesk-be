"""Typed per-call state and deterministic screening boundaries."""

import asyncio
from collections.abc import Set
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from time import monotonic
from typing import Literal, Protocol

from voice_agent.adapters.voice_catalogue import is_male
from voice_agent.core.config import SECONDS_PER_MINUTE
from voice_agent.modules.screening.contracts import (
    AnswerEvidence,
    Attempt,
    CloseReason,
    FollowUp,
    FrozenScreening,
    Language,
    OpeningConfirmation,
    Outcome,
    PartialAnswer,
    Question,
    QuestionProgress,
    QuestionResolution,
    TranscriptTurn,
)

MAX_FOLLOW_UPS = 2
MAX_OFF_TOPIC_WARNINGS = 5
ANSWER_ADDITION_PAUSE_SECONDS = 2.0
MAX_ANSWER_REVIEW_TURNS = 8
MAX_ANSWER_REVIEW_CHARACTERS = 400
OUTCOMES: dict[CloseReason, Outcome] = {
    CloseReason.FINISHED: "completed",
    CloseReason.DECLINED: "declined",
    CloseReason.CANDIDATE_ENDED: "declined",
    CloseReason.UNAVAILABLE: "callback_requested",
    CloseReason.WRONG_PERSON: "wrong_person",
    CloseReason.RECRUITER: "human_requested",
    CloseReason.INACTIVITY: "timeout",
    CloseReason.OPENING_TIMEOUT: "timeout",
    CloseReason.TIME_LIMIT: "timeout",
    CloseReason.CALL_TIME_LIMIT: "timeout",
    CloseReason.CONSENT_WITHDRAWN: "consent_withdrawn",
    CloseReason.OFF_TOPIC_LIMIT: "disconnected",
    CloseReason.LANGUAGE_UNAVAILABLE: "disconnected",
}


def _plain(text: str) -> str:
    """Compare spoken lines without case or spacing differences."""
    return " ".join(text.casefold().split())


class ScreeningStore(Protocol):
    """Persist question progress and transcripts during the call."""

    async def save_progress(
        self, attempt: Attempt, progress: QuestionProgress, *, previous: QuestionProgress | None
    ) -> bool: ...

    async def transcript(self, attempt: Attempt, turn: TranscriptTurn) -> None: ...

    async def answer_turns(
        self, attempt: Attempt, sequences: list[int]
    ) -> list[AnswerEvidence]: ...


class Phase(StrEnum):
    IDENTITY = "identity"
    WILLINGNESS = "willingness"
    SCREENING = "screening"
    ENDING = "ending"


class SaveFailure(StrEnum):
    """Why an answer write did not advance the interview."""

    NOT_SCREENING = "not_screening"
    STALE_QUESTION = "stale_question"
    QUESTION_NOT_PRESENTED = "question_not_presented"
    COMPLETION_STILL_PENDING = "completion_still_pending"
    TURN_ALREADY_HANDLED = "turn_already_handled"
    WRITE_REJECTED = "write_rejected"
    DATABASE_UNAVAILABLE = "database_unavailable"


@dataclass(slots=True)
class AnswerCompletion:
    """Track the acknowledgement until the caller finishes or adds detail."""

    turn: int
    message: str
    spoken_at: float | None = None


class ScreeningSession:
    """Track one caller, question, transcript sequence and close reason."""

    def __init__(
        self,
        attempt: Attempt,
        snapshot: FrozenScreening,
        store: ScreeningStore,
        sequence: int = 1,
        *,
        saved_progress: list[QuestionProgress] | None = None,
        resume_deadline: datetime | None = None,
    ) -> None:
        self.attempt, self.snapshot, self.store = attempt, snapshot, store
        self.resume_deadline = resume_deadline
        self.phase = Phase.IDENTITY
        self._saved_progress = {item.position: item for item in saved_progress or ()}
        self.resolved = snapshot.resolved_positions | self._saved_progress.keys()
        self.confirmed = snapshot.confirmed_positions | {
            item.position for item in self._saved_progress.values() if item.status == "answered"
        }
        self.turn = 0
        self.caller_speaking = False
        self.awaiting_final_turn = False
        self.bot_speaking = False
        self.tool_pending = False
        self.response_pending = False
        self.finishing_answer = False
        self.screening_started_at: datetime | None = None
        self.end_reason: CloseReason | None = None
        self._revisit_position: int | None = None
        self._introduced_positions = set(self.resolved)
        self._asked_position: int | None = None
        self._evidence_by_position: dict[int, list[TranscriptTurn]] = {}
        self._late_evidence: dict[int, list[int]] = {}
        self._completion: AnswerCompletion | None = None
        self.last_agent_reply: str | None = None
        self._last_answer_turn = 0
        self._last_review_turn: int | None = None
        self._last_resolution: QuestionResolution | None = None
        self._follow_ups: dict[int, set[str]] = {}
        self._recent_follow_ups: dict[int, tuple[Language, str]] = {}
        self._last_follow_up_turn = 0
        self._pending_follow_up: tuple[int, str] | None = None
        self._unheard_follow_up: tuple[int, str] | None = None
        self._last_reply_turn = 0
        self._delivered_opening: tuple[Phase, Language] | None = None
        # A reconnect's time notice changes as the clock runs, so match what was actually said.
        self._consent_prompts: set[tuple[Language, str]] = set()
        self._recruiter_prompt_turn: int | None = None
        self._stop_prompt_turn: int | None = None
        self._sequence = sequence
        self._answer_lock = asyncio.Lock()
        self._transcript_lock = asyncio.Lock()
        self.allowed_languages = tuple(snapshot.config.allowed_languages or [snapshot.language])
        self.language: Language = (
            "en-IN" if "en-IN" in self.allowed_languages else self.allowed_languages[0]
        )
        self.warning_count = 0
        self.translations: dict[tuple[Language, str], str] = {}

    @property
    def hindi(self) -> bool:
        """Use the current language for fixed conversational replies."""
        return self.language == "hi-IN"

    @property
    def am_doing(self) -> str:
        """End a Hindi "I am doing" verb in the form that matches the call's voice."""
        return "रहा हूँ" if is_male(self.snapshot.config.voice) else "रही हूँ"

    def language_state(self) -> dict[str, object]:
        """Expose the admin's language rules and the current choice to the model."""
        return {
            "active_language": self.language,
            "allowed_languages": self.allowed_languages,
            "warning_count": self.warning_count,
            "warning_limit": MAX_OFF_TOPIC_WARNINGS,
        }

    def spoken_text(self, original: str, language: Language) -> str | None:
        """Return the authored text or the translation already prepared for this call."""
        if language == self.snapshot.language:
            return original
        return self.translations.get((language, original))

    def off_topic_warning(self) -> int | None:
        """Count at most one policy warning per caller turn."""
        if self.warning_count >= MAX_OFF_TOPIC_WARNINGS:
            return None
        if not self.reply_to_caller(during_opening=self.in_opening):
            return None
        self.warning_count += 1
        return self.warning_count

    @property
    def question(self) -> Question | None:
        """Return the selected earlier question or the next unresolved question in order."""
        return next(
            (
                question
                for question in self.snapshot.questions
                if question.position == self._revisit_position
                or (self._revisit_position is None and question.position not in self.resolved)
            ),
            None,
        )

    @property
    def revisitable_positions(self) -> list[int]:
        """List earlier questions left unanswered, in the frozen screening order."""
        return [
            question.position
            for question in self.snapshot.questions
            if question.position in self.resolved and question.position not in self.confirmed
        ]

    @property
    def earlier_call_positions(self) -> set[int]:
        """Questions covered on an earlier call and not reopened on this one."""
        return self.snapshot.resolved_positions - self._saved_progress.keys()

    @property
    def revisit_targets(self) -> list[int]:
        """Return resolved questions other than the active one that can be reopened."""
        current = self.question
        active_position = current.position if current else None
        return sorted((self.confirmed | set(self.revisitable_positions)) - {active_position})

    def introduce_question(self, position: int) -> bool:
        """Reserve the spoken question number for its initial introduction."""
        if position in self._introduced_positions:
            return False
        self._introduced_positions.add(position)
        return True

    async def revisit(self, position: int | None, *, allow_addition: bool = False) -> int | None:
        """Reopen a question while retaining its original answer and evidence."""
        async with self._answer_lock:
            eligible = self.revisitable_positions
            selected = position if position is not None else next(iter(eligible), None)
            addition = allow_addition and position is not None and position in self.confirmed
            if (
                selected is None
                or (selected not in eligible and not addition)
                or not self.reply_to_caller()
            ):
                return None
            self._revisit_position = selected
            # A confirmed question was already heard, even if its repeat is interrupted.
            self._asked_position = selected if addition else None
            if addition:
                self._evidence_by_position.setdefault(selected, [])
            self._completion = None
            return selected

    @property
    def _current_evidence(self) -> list[TranscriptTurn]:
        if self._asked_position is None:
            return []
        return self._evidence_by_position.get(self._asked_position, [])

    @property
    def question_presented(self) -> bool:
        """Check whether the active question has been heard and can receive evidence."""
        question = self.question
        return bool(question and question.position == self._asked_position)

    @property
    def awaiting_answer_completion(self) -> bool:
        """Tell the model whether it already invited additions to this answer."""
        return self._completion is not None

    @property
    def answer_addition_prompt(self) -> str | None:
        """Return the RP wording used for the active completion invitation."""
        return self._completion.message if self._completion else None

    @property
    def answer_confirmation_heard(self) -> bool:
        """Check that the full invitation played before the current caller turn."""
        completion = self._completion
        return bool(completion and completion.spoken_at is not None and completion.turn < self.turn)

    @property
    def in_opening(self) -> bool:
        """Identify the gates before the screening clock starts."""
        return self.phase in (Phase.IDENTITY, Phase.WILLINGNESS)

    @property
    def opening_prompt_delivered(self) -> bool:
        """Confirm the current opening prompt played in the active language."""
        return self._delivered_opening == (self.phase, self.language)

    @property
    def recruiter_confirmation_pending(self) -> bool:
        """Allow confirmation only on the turn after the candidate heard the question."""
        return self._recruiter_prompt_turn == self.turn - 1

    def recruiter_confirmation_prompt(self) -> str:
        """Ask whether to note a request to speak with HR."""
        return (
            "क्या मैं स्क्रीनिंग यहीं खत्म करके रिक्रूटर से आपको संपर्क करने के लिए कहूँ?"
            if self.hindi
            else "Should I end the screening here and ask a recruiter to contact you?"
        )

    @property
    def stop_confirmation_pending(self) -> bool:
        """Allow a stop confirmation on the turn after the complete prompt played."""
        return self._stop_prompt_turn == self.turn - 1

    def stop_confirmation_prompt(self) -> str:
        """Confirm that the candidate wants the entire screening to end."""
        return (
            "क्या आप अभी पूरी स्क्रीनिंग खत्म करना चाहेंगे?"
            if self.hindi
            else "Would you like to end the screening now?"
        )

    @property
    def reviewed_answer_this_turn(self) -> bool:
        """Keep the same caller turn open for the decision after a stored answer lookup."""
        return self._last_review_turn == self.turn

    def progress(
        self,
        *,
        include_evidence: bool = False,
        exclude_evidence: Set[int] = frozenset(),
        evidence_limit: int = MAX_ANSWER_REVIEW_TURNS,
    ) -> dict[str, object]:
        """Expose the service's current question and permitted follow-ups to the model."""
        current = self.question
        state: dict[str, object] = {
            "phase": self.phase.value,
            "resolved_count": len(self.resolved),
            "confirmed_count": len(self.confirmed),
            "question_count": len(self.snapshot.questions),
            "is_last_question": current is not None
            and not any(
                question.position != current.position and question.position not in self.resolved
                for question in self.snapshot.questions
            ),
            "current_question": current.model_dump(exclude={"rubric"}) if current else None,
            "revisitable_positions": self.revisitable_positions,
            "covered_on_earlier_call": sorted(self.earlier_call_positions),
            "revisiting_question": self._revisit_position is not None,
            "question_presented": self.question_presented,
            "awaiting_answer_completion": self.awaiting_answer_completion,
            "answer_addition_prompt": self._completion.message if self._completion else None,
            "last_follow_up": self.current_follow_up,
            "unheard_follow_up": self.unheard_follow_up,
            "followups_remaining": self.remaining_follow_ups(current.position) if current else 0,
        }
        if include_evidence:
            state["candidate_evidence"] = [
                {
                    "turn": item.sequence_no,
                    "text": item.turn_text[:MAX_ANSWER_REVIEW_CHARACTERS],
                }
                for item in self.answer_evidence(exclude_evidence)[-evidence_limit:]
            ]
        return state

    def answer_evidence(self, exclude: Set[int] = frozenset()) -> list[TranscriptTurn]:
        """Return captured candidate turns that belong to the open question."""
        if not self.question_presented:
            return []
        return [item for item in self._current_evidence if item.sequence_no not in exclude]

    async def review_answer(
        self, position: int, *, exclude_evidence: Set[int] = frozenset()
    ) -> dict[str, object] | None:
        """Check stored transcript turns scoped to one current or completed question."""
        if self.phase is not Phase.SCREENING or self.reviewed_answer_this_turn:
            return None
        question = self.question
        if question and question.position == position and self.question_presented:
            status = "in_progress"
            sequences = [item.sequence_no for item in self._current_evidence]
        elif position in self.resolved:
            saved = self._saved_progress.get(position)
            if saved:
                status, sequences = saved.status, saved.evidence_turns
            else:
                status = "answered" if position in self.confirmed else "resolved"
                sequences = []
        else:
            return None
        self._last_review_turn = self.turn
        eligible = [sequence for sequence in sequences if sequence not in exclude_evidence]
        evidence = await self.store.answer_turns(self.attempt, eligible[-MAX_ANSWER_REVIEW_TURNS:])
        return {
            "position": position,
            "status": status,
            "candidate_evidence": [item.model_dump() for item in evidence],
        }

    def has_answer_turn(self, turn: int | None) -> bool:
        """Check that a cited candidate turn belongs to the open question."""
        return self.question_presented and any(
            item.sequence_no == turn for item in self._current_evidence
        )

    @property
    def latest_question_turn(self) -> int | None:
        """Return the last candidate utterance in the current question's evidence window."""
        evidence = self._current_evidence
        return evidence[-1].sequence_no if evidence and self.question_presented else None

    def greeting(self) -> str:
        """Disclose the AI and ask who answered before exposing application details."""
        name = self.snapshot.config.candidate_name.split()[0]
        if self.resume_deadline:
            if self.hindi:
                return f"मैं फ़्रंटडेस्क की एआई सहायक हूँ। क्या मैं अभी भी {name} से बात कर {self.am_doing}?"
            return f"It's Frontdesk’s AI assistant again. Is this still {name}?"
        if self.hindi:
            return f"नमस्ते, मैं फ़्रंटडेस्क की एआई सहायक हूँ। क्या आप {name} हैं?"
        return f"Hello, I'm Frontdesk's AI screening assistant. Am I speaking with {name}?"

    def candidate_turn(self) -> None:
        """Count any final caller turn so that tools can act on it once."""
        if self._pending_follow_up:
            # The caller talked over it, so it was never asked and must not use the allowance.
            position, prompt = self._unheard_follow_up = self._pending_follow_up
            self._follow_ups[position].discard(_plain(prompt))
            self._recent_follow_ups.pop(position, None)
            self._pending_follow_up = None
        self.turn += 1
        self.caller_speaking = False
        self.awaiting_final_turn = False
        self.response_pending = False

    def waiting_for_reply(self, turn: int) -> bool:
        """Allow a short acknowledgement while the current caller waits for a response."""
        return (
            self.turn == turn
            and self.phase is Phase.SCREENING
            and not self.finishing_answer
            and not self.caller_speaking
            and not self.bot_speaking
            and (self.response_pending or self.tool_pending)
        )

    def confirm_opening(self, decision: OpeningConfirmation) -> bool:
        """Advance one gate per caller turn once the model has understood the reply."""
        if (
            decision.gate != self.phase
            or not self.opening_prompt_delivered
            or self.turn <= self._last_action_turn
        ):
            return False
        self.phase = Phase.WILLINGNESS if self.phase is Phase.IDENTITY else Phase.SCREENING
        self._last_answer_turn = self.turn
        return True

    def reopen_turn(self) -> None:
        """Allow one more reply to a caller turn that still needs one."""
        self._last_answer_turn = min(self._last_answer_turn, self.turn - 1)
        self._last_reply_turn = min(self._last_reply_turn, self.turn - 1)

    def consent_prompt(self) -> str:
        """Disclose what will be captured before asking to proceed."""
        config = self.snapshot.config
        duration = config.duration_seconds
        if self.resume_deadline:
            left = (self.resume_deadline - datetime.now(UTC)).total_seconds()
            duration = max(0, min(duration, int(left)))
        minutes, seconds = divmod(duration, SECONDS_PER_MINUTE)
        if self.resume_deadline:
            notice = self._interruption_notice(minutes)
        else:
            amount = duration if seconds else minutes
            if self.hindi:
                unit = "सेकंड" if seconds else "मिनट"
                notice = f"स्क्रीनिंग में अधिकतम {amount} {unit} लगेंगे।"
            else:
                unit = "seconds" if seconds else "minute" if minutes == 1 else "minutes"
                notice = f"This screening takes up to {amount} {unit}."
        if self.hindi:
            capture = "कॉल की रिकॉर्डिंग और लिखित विवरण" if config.record_audio else "लिखित विवरण"
            ask = "क्या हम आगे बढ़ें?" if self.resume_deadline else "क्या यह ठीक है?"
            prompt = f"{notice} मूल्यांकन के लिए हम {capture} रखेंगे। {ask}"
        else:
            capture = (
                "record the audio and keep a transcript"
                if config.record_audio
                else "keep a written transcript"
            )
            ask = "Shall we continue?" if self.resume_deadline else "Does that work for you?"
            prompt = f"{notice} We'll {capture} for evaluation. {ask}"
        self._consent_prompts.add((self.language, prompt))
        return prompt

    def _interruption_notice(self, minutes: int) -> str:
        """Say why we are calling again, how far the last call got and the time left."""
        done, total = len(self.earlier_call_positions), len(self.snapshot.questions)
        if self.hindi:
            reached = f"{total} में से {done} सवाल हो चुके थे" if done else "पहला सवाल अभी पूरा नहीं हुआ था"
            left = f"करीब {minutes} मिनट" if minutes else "एक मिनट से कम समय"
            return f"हमारी पिछली कॉल बीच में कट गई थी। {reached}, और अभी {left} बाकी है।"
        reached = (
            f"We'd covered {done} of the {total} questions"
            if done
            else "We hadn't finished the first question"
        )
        unit = "minute" if minutes == 1 else "minutes"
        left = f"about {minutes} {unit}" if minutes else "less than a minute"
        return f"Our last call was interrupted. {reached}, and we have {left} left."

    def question_mix(self) -> dict[str, int]:
        """Count the categories in the frozen screening without exposing question text."""
        technical = sum(question.category == "technical" for question in self.snapshot.questions)
        return {"technical": technical, "general": len(self.snapshot.questions) - technical}

    def opening_prompt(self, *, explain_format: bool = False) -> str:
        """Reply with the current gate, optionally explaining the verified format."""
        if self.phase is Phase.IDENTITY:
            return self.greeting()
        prompt = self.consent_prompt()
        if not explain_format:
            return prompt
        mix = self.question_mix()
        if self.hindi:
            if not mix["general"]:
                overview = "इस स्क्रीनिंग में तकनीकी सवाल हैं।"
            elif not mix["technical"]:
                overview = "इस स्क्रीनिंग में सामान्य सवाल हैं।"
            else:
                overview = "इस स्क्रीनिंग में तकनीकी और सामान्य, दोनों तरह के सवाल हैं।"
        elif not mix["general"]:
            overview = "This is a technical screening."
        elif not mix["technical"]:
            overview = "This screening has general questions."
        else:
            overview = "This screening has both technical and general questions."
        return f"{overview} {prompt}"

    def request_close(self, reason: CloseReason) -> bool:
        """Accept the first valid close request."""
        if self.end_reason is not None:
            return False
        if reason is CloseReason.DECLINED and not self.in_opening:
            return False
        if reason is CloseReason.CANDIDATE_ENDED and self.phase is not Phase.SCREENING:
            return False
        if reason is CloseReason.FINISHED:
            if self.phase is not Phase.SCREENING:
                return False
            if any(q.required and q.position not in self.resolved for q in self.snapshot.questions):
                return False
        self.end_reason = reason
        self.phase = Phase.ENDING
        return True

    def request_follow_up(self, follow_up: FollowUp) -> bool:
        """Permit at most two clarifications and at most one per caller reply."""
        question = self.question
        if (
            self.phase is not Phase.SCREENING
            or self.finishing_answer
            or question is None
            or not self.question_presented
            or not question.allow_follow_up
            or question.position != follow_up.position
            or self.turn <= self._last_action_turn
        ):
            return False
        asked = self._follow_ups.setdefault(question.position, set())
        wording = _plain(follow_up.prompt)
        if len(asked) >= MAX_FOLLOW_UPS or wording in asked:
            return False
        asked.add(wording)
        self._last_follow_up_turn = self.turn
        self._recent_follow_ups[question.position] = (self.language, follow_up.prompt)
        self._pending_follow_up = (question.position, follow_up.prompt)
        self._unheard_follow_up = None
        return True

    @property
    def current_follow_up(self) -> str | None:
        """Return the latest follow-up for the active question and language."""
        question = self.question
        recent = self._recent_follow_ups.get(question.position) if question else None
        if recent and recent[0] == self.language:
            return recent[1]
        return None

    @property
    def pending_follow_up(self) -> str | None:
        """Return the follow-up that was sent to the caller but has not fully played."""
        return self._pending_follow_up[1] if self._pending_follow_up else None

    @property
    def unheard_follow_up(self) -> str | None:
        """Return the active question's follow-up that the caller talked over."""
        question, unheard = self.question, self._unheard_follow_up
        return unheard[1] if unheard and question and unheard[0] == question.position else None

    def remaining_follow_ups(self, position: int) -> int:
        """Report the allowance for the model immediately after a clarification."""
        question = self.question
        if not question or question.position != position or not question.allow_follow_up:
            return 0
        return MAX_FOLLOW_UPS - len(self._follow_ups.get(position, set()))

    @property
    def replying_to_follow_up(self) -> bool:
        """Identify the first caller turn after a follow-up on the active question."""
        return self.current_follow_up is not None and self._last_follow_up_turn == self.turn - 1

    @property
    def _last_action_turn(self) -> int:
        return max(self._last_answer_turn, self._last_follow_up_turn, self._last_reply_turn)

    def reply_to_caller(self, *, during_opening: bool = False) -> bool:
        """Allow one conversational reply without advancing the question."""
        can_reply = self.in_opening if during_opening else self.phase is Phase.SCREENING
        if not can_reply or self.finishing_answer:
            return False
        if self.turn <= self._last_action_turn:
            return False
        self._last_reply_turn = self.turn
        return True

    def skip_notice(self) -> str:
        """Tell the candidate the question will be left unanswered."""
        return (
            "ठीक है, हम इस सवाल को बिना जवाब के छोड़ देते हैं।"
            if self.hindi
            else "Okay, I'll leave this question unanswered."
        )

    def goodbye(self) -> str:
        """Use a fixed closing phrase with a reason when it helps the candidate."""
        if self.end_reason is CloseReason.UNAVAILABLE:
            return (
                "हम आपको दूसरा समय चुनने के लिए एक लिंक ईमेल करेंगे। बताने के लिए धन्यवाद।"
                if self.hindi
                else "We'll email you a link to pick another time. Thanks for letting me know."
            )
        if self.end_reason is CloseReason.RECRUITER:
            return (
                f"मैं एचआर से बात करने का आपका अनुरोध दर्ज कर {self.am_doing}। धन्यवाद।"
                if self.hindi
                else "I'll note that you'd like to speak with HR. Thanks for your time."
            )
        if self.end_reason is CloseReason.INACTIVITY:
            return (
                f"कोई जवाब नहीं मिला, इसलिए मैं कॉल समाप्त कर {self.am_doing}। धन्यवाद।"
                if self.hindi
                else "I haven't heard a response, so I'll end the call now. Thank you."
            )
        if self.end_reason is CloseReason.OFF_TOPIC_LIMIT:
            return (
                f"हम स्क्रीनिंग पर वापस नहीं आ पाए, इसलिए मैं कॉल समाप्त कर {self.am_doing}। धन्यवाद।"
                if self.hindi
                else "We haven't been able to stay on the screening, so I'll end the call here. "
                "Thank you for your time."
            )
        if self.end_reason is CloseReason.LANGUAGE_UNAVAILABLE:
            return (
                "हम इस भाषा में स्क्रीनिंग जारी नहीं रख पा रहे हैं। आपके समय के लिए धन्यवाद।"
                if self.hindi
                else "We can't continue in this language right now. Thank you for your time."
            )
        if self.end_reason is CloseReason.TIME_LIMIT:
            return (
                f"स्क्रीनिंग का समय पूरा हो गया है, इसलिए मैं अब कॉल समाप्त कर {self.am_doing}। "
                "आपके समय के लिए धन्यवाद। नमस्ते।"
                if self.hindi
                else "The screening time is up, so I'll end the call here. "
                "Thanks for your time. Goodbye."
            )
        if self.end_reason is CloseReason.CALL_TIME_LIMIT:
            return (
                f"इस कॉल की समय सीमा पूरी हो गई है, इसलिए मैं अब कॉल समाप्त कर {self.am_doing}। "
                "आपके समय के लिए धन्यवाद। नमस्ते।"
                if self.hindi
                else "We've reached the call's time limit, so I'll end it here. "
                "Thanks for your time. Goodbye."
            )
        if self.end_reason is CloseReason.OPENING_TIMEOUT:
            return (
                "आज स्क्रीनिंग शुरू नहीं हो सकी। आपके समय के लिए धन्यवाद।"
                if self.hindi
                else "We couldn't get started today. Thank you for your time."
            )
        farewell = (
            "आपके समय के लिए धन्यवाद, नमस्ते।" if self.hindi else "Thank you for your time, goodbye."
        )
        if self.end_reason in (CloseReason.DECLINED, CloseReason.CANDIDATE_ENDED):
            acknowledgement = (
                "कोई बात नहीं। हम आपके फ़ैसले का सम्मान करते हैं।"
                if self.hindi
                else "No problem. We respect your decision."
            )
            return f"{acknowledgement} {farewell}"
        if self.end_reason is CloseReason.WRONG_PERSON:
            acknowledgement = (
                f"ओह, लगता है मैं किसी और से बात कर {self.am_doing}।"
                if self.hindi
                else "Oh, I think I've reached the wrong person."
            )
            return f"{acknowledgement} {farewell}"
        if (
            self.end_reason is CloseReason.FINISHED
            and self._last_resolution
            and self._last_resolution.status == "skipped"
        ):
            return f"{self.skip_notice()} {farewell}"
        return farewell

    def partial_answer(self) -> PartialAnswer | None:
        """Return only candidate turns attached to the last unanswered question."""
        question = self.question
        if not question or question.position != self._asked_position or not self._current_evidence:
            return None
        return PartialAnswer(
            position=question.position,
            evidence_turns=[item.sequence_no for item in self._current_evidence],
        )

    def late_evidence(self) -> dict[str, list[int]]:
        """Return turns spoken after a resolution and before the next complete question."""
        return {str(position): list(turns) for position, turns in self._late_evidence.items()}

    def invite_additions(self, message: str) -> bool:
        """Keep the question open while a model-generated acknowledgement plays."""
        if not self.question_presented or not self._current_evidence or not self.reply_to_caller():
            return False
        self._completion = AnswerCompletion(self.turn, message)
        self._unheard_follow_up = None
        return True

    def continue_answer(self) -> bool:
        """Give the caller the floor and retire the previous completion invitation."""
        if not self.question_presented or not self.reply_to_caller():
            return False
        self._completion = None
        return True

    def answer_pause_elapsed(self) -> bool:
        """Allow a transition only after a full acknowledgement and a quiet pause."""
        completion = self._completion
        return bool(
            self.phase is Phase.SCREENING
            and completion is not None
            and completion.turn == self.turn
            and completion.spoken_at is not None
            and monotonic() - completion.spoken_at >= ANSWER_ADDITION_PAUSE_SECONDS
            and not self.caller_speaking
            and not self.awaiting_final_turn
            and not self.bot_speaking
            and not self.finishing_answer
        )

    async def resolve(
        self,
        decision: QuestionResolution,
        *,
        after_pause: bool = False,
        exclude_evidence: Set[int] = frozenset(),
    ) -> SaveFailure | None:
        """Resolve the current question by persisting progress and transcript references."""
        async with self._answer_lock:
            question = self.question
            current_turn = self.turn
            if self.phase is not Phase.SCREENING:
                return SaveFailure.NOT_SCREENING
            if not question or question.position != decision.position:
                return SaveFailure.STALE_QUESTION
            if after_pause and not self.answer_pause_elapsed():
                return SaveFailure.COMPLETION_STILL_PENDING
            if not after_pause and current_turn <= self._last_action_turn:
                return SaveFailure.TURN_ALREADY_HANDLED
            if not self.question_presented:
                return SaveFailure.QUESTION_NOT_PRESENTED
            previous = self._saved_progress.get(decision.position)
            evidence_turns = [item.sequence_no for item in self.answer_evidence(exclude_evidence)]
            if previous and previous.status == "answered" and decision.status != "answered":
                progress = previous
            else:
                if previous:
                    evidence_turns = sorted(set(previous.evidence_turns + evidence_turns))
                progress = QuestionProgress(
                    position=decision.position,
                    status=decision.status,
                    evidence_turns=evidence_turns,
                )
            # The newest call is graded, so a reopened question that got no better answer
            # leaves the earlier call's answer in place.
            keeps_earlier_answer = decision.position in self.earlier_call_positions and (
                decision.status == "skipped"
                or (decision.position in self.confirmed and decision.status != "answered")
            )
            if not keeps_earlier_answer:
                if progress != previous and not await self.store.save_progress(
                    self.attempt, progress, previous=previous
                ):
                    return SaveFailure.WRITE_REJECTED
                self._saved_progress[decision.position] = progress
            self.resolved.add(decision.position)
            if progress.status == "answered":
                self.confirmed.add(decision.position)
            self._revisit_position = None
            self._completion = None
            self._last_answer_turn = current_turn
            self._last_resolution = QuestionResolution(
                position=progress.position, status=progress.status
            )
            return None

    async def record(
        self,
        speaker: Literal["candidate", "agent"],
        value: str,
        *,
        interrupted: bool = False,
    ) -> None:
        """Record completed utterances without relying on transient model memory."""
        if not value.strip():
            return
        async with self._transcript_lock:
            sequence = self._sequence
            transcript = TranscriptTurn(
                sequence_no=sequence,
                speaker=speaker,
                spoken_at=datetime.now(UTC),
                turn_text=value,
                interrupted=interrupted,
            )
            await self.store.transcript(self.attempt, transcript)
            self._sequence += 1
            if speaker == "agent" and not interrupted:
                self.last_agent_reply = value
                if self._pending_follow_up and _plain(self._pending_follow_up[1]) in _plain(value):
                    self._pending_follow_up = None
            if (
                speaker == "agent"
                and not interrupted
                and self.in_opening
                and (
                    self.greeting() in value
                    if self.phase is Phase.IDENTITY
                    else any(
                        language == self.language and prompt in value
                        for language, prompt in self._consent_prompts
                    )
                )
            ):
                self._delivered_opening = (self.phase, self.language)
            if (
                speaker == "agent"
                and not interrupted
                and self.phase in (Phase.WILLINGNESS, Phase.SCREENING)
                and self.recruiter_confirmation_prompt() in value
            ):
                self._recruiter_prompt_turn = self.turn
            if (
                speaker == "agent"
                and not interrupted
                and self.phase is Phase.SCREENING
                and self.stop_confirmation_prompt() in value
            ):
                self._stop_prompt_turn = self.turn
                self._completion = None
            question = self.question
            if self.phase is not Phase.SCREENING or question is None:
                return
            if speaker == "agent":
                completion = self._completion
                if completion and not interrupted and completion.message in value:
                    completion.spoken_at = monotonic()
                spoken_question = self.spoken_text(question.prompt_text, self.language)
                if (
                    spoken_question
                    and not self.question_presented
                    and not interrupted
                    and _plain(spoken_question) in _plain(value)
                ):
                    self._asked_position = question.position
                    self._evidence_by_position.setdefault(question.position, [])
            elif self.question_presented:
                self._current_evidence.append(transcript)
            elif self._asked_position is not None and self._asked_position in self.resolved:
                self._late_evidence.setdefault(self._asked_position, []).append(sequence)
