"""Conversation nodes and their tool schemas for the Flows implementation."""

from enum import StrEnum
from typing import Any, Literal

from pydantic import AliasChoices, Field

from voice_agent.modules.screening.contracts import (
    Contract,
    FollowUp,
    QuestionResolution,
    ShortText,
)


class Node(StrEnum):
    IDENTITY = "verify_identity"
    CONSENT = "ask_consent"
    QUESTION = "screen_question"
    FOLLOW_UP = "follow_up"
    COMPLETION = "finish_answer"
    STOP = "confirm_stop"
    RECRUITER = "confirm_recruiter"
    GUARD = "policy_guard"
    CLOSE = "close_call"


FAREWELL = (
    "One short, warm goodbye. The service has just said that the call is ending and why, so do not "
    "say that again."
)


class AnswerCaller(Contract):
    reply: ShortText = Field(
        max_length=400,
        description="Your whole spoken reply, in your own words and the active language. Answer "
        "exactly what they asked in one or two short sentences, using only facts_for_caller. If it "
        "is not there, say you don't have that and the recruiter can help. Then lead back in a few "
        "words: before consent, ask if they're okay to go ahead. During a question, hand it back "
        "briefly, such as 'So, tell me about that API', without reading it all out again. If they "
        "have a question but have not asked it yet, just invite it. When service_speaks_next is "
        "set, give only the answer, because the service says that line straight after you.",
    )


class OpeningCheck(Contract):
    acknowledgement: ShortText | None = Field(default=None, max_length=90)


class IdentityCheck(OpeningCheck):
    caller_asked_question: bool = Field(
        default=False,
        description="True when the same reply also asks a question, so it gets answered next.",
    )


type LanguageReply = Literal["options", "unavailable", "already_active", "switched"]
LANGUAGE_WORDING_LIMIT = 120


class LanguageChoice(Contract):
    requested_language: Literal["en-IN", "hi-IN", "unsupported", "options"] = Field(
        validation_alias=AliasChoices("requested_language", "language"),
        description="The language the caller asked for, even when unavailable.",
    )
    reply_for: LanguageReply = Field(description="The outcome predicted from allowed_languages.")
    wording: ShortText = Field(
        max_length=LANGUAGE_WORDING_LIMIT,
        description="A short language acknowledgement or refusal only. End the sentence.",
    )


class Answer(QuestionResolution):
    acknowledgement: ShortText | None = Field(
        default=None,
        max_length=150,
        description="One short question inviting additions. No assessment or recap. End with ?.",
    )
    follow_up: ShortText | None = Field(
        default=None,
        max_length=240,
        description="For an insufficient answer with follow-ups left, ask one neutral question.",
    )


class AnswerTransition(QuestionResolution):
    status: Literal["answered", "skipped", "no_answer", "insufficient"] = Field(
        description="Judge everything the caller said about this question, not only the latest "
        "turn. answered: they gave a usable answer. insufficient: they gave a partial or thin "
        "answer. skipped: they never attempted an answer. no_answer: they said they don't know."
    )
    transition: ShortText | None = Field(
        default=None,
        max_length=120,
        description="A brief, natural bridge. The service announces and reads the next question.",
    )
    farewell: ShortText | None = Field(default=None, max_length=180, description=FAREWELL)


class AdvanceQuestion(AnswerTransition):
    request: ShortText = Field(
        max_length=150,
        description="Quote the exact words that request advancing to the next question.",
    )


class ConfirmAnswer(AnswerTransition):
    request: ShortText = Field(
        max_length=150,
        description="Quote the caller declining to add more, such as 'nothing else'.",
    )


class QuestionLookup(Contract):
    position: int | None = Field(default=None, ge=1, le=30)


class AnswerLookup(QuestionLookup):
    read_back: bool = Field(
        default=False, description="True when the caller asks you to repeat or summarize an answer."
    )
    request: ShortText = Field(
        max_length=150,
        description="Quote the caller's request to check or hear their answer.",
    )
    acknowledgement: ShortText | None = Field(
        default=None,
        max_length=150,
        description="For a capture check, a short reply to speak only if an answer is found.",
    )


class ContinueAnswer(Contract):
    acknowledgement: ShortText | None = Field(
        default=None,
        max_length=100,
        description="A few words to keep them going, such as 'Go on.' No assessment and no new "
        "question: use ask_follow_up for that.",
    )


class RevisitQuestion(Contract):
    position: int = Field(
        ge=1,
        le=30,
        description="The destination question number from service_progress.revisit_targets.",
    )
    acknowledgement: ShortText | None = Field(default=None, max_length=100)
    repeat_question: bool = Field(
        default=True,
        description=(
            "Use false when they want to add to a confirmed answer and did not ask "
            "to hear its question again. Put a short invitation in acknowledgement."
        ),
    )


class ScreenReply(Contract):
    intent: Literal[
        "repeat_question",
        "repeat_follow_up",
        "clarify",
        "clarify_navigation",
        "decline_hint",
        "read_back_answer",
    ] = Field(
        description="repeat_question and repeat_follow_up: only when they ask to hear it again. "
        "If they ask for the next question, use advance_question instead of this tool."
    )
    wording: ShortText | None = Field(
        default=None,
        max_length=360,
        description="Two short sentences at most. For readback, summarize without feedback.",
    )


class OpeningExit(Contract):
    reason: Literal["declined", "wrong_person", "candidate_unavailable"]
    farewell: ShortText | None = Field(default=None, max_length=180, description=FAREWELL)


class ConfirmedExit(Contract):
    choice: Literal["continue_screening", "exit_screening", "unclear"] = Field(
        description="exit_screening: they said yes to what they were just asked, such as 'Yes "
        "please'. continue_screening: they said no or want to carry on, such as 'No, continue'. "
        "unclear: neither."
    )
    farewell: ShortText | None = Field(default=None, max_length=180, description=FAREWELL)


class ScreeningExit(Contract):
    reason: Literal["wrong_person", "candidate_unavailable"]


class PolicyWarning(Contract):
    reason: Literal["coaching", "off_topic", "manipulation"]
    wording: ShortText | None = Field(default=None, max_length=180)


def tool_parameters(contract: type[Contract]) -> tuple[dict[str, Any], list[str]]:
    """Inline Pydantic's local definitions before Flows extracts the tool properties."""
    schema = contract.model_json_schema()
    definitions = schema.get("$defs", {})

    def inline(value: Any) -> Any:
        if isinstance(value, list):
            return [inline(item) for item in value]
        if not isinstance(value, dict):
            return value
        fields = {key: inline(item) for key, item in value.items() if key != "$ref"}
        if reference := value.get("$ref"):
            return inline(definitions[reference.removeprefix("#/$defs/")]) | fields
        return fields

    # Pipecat's function schema carries properties and required fields, but no root $defs.
    return inline(schema["properties"]), schema.get("required", [])


NODE_INSTRUCTIONS: dict[Node, str] = {
    Node.IDENTITY: (
        "Confirm who answered. Use confirm_identity only on an explicit answer to the identity "
        "question; a bare hello or silence confirms nothing. For a voicemail or automated "
        "greeting, use repeat_opening. If the caller says they can't talk now, use "
        "leave_before_start with candidate_unavailable."
    ),
    Node.CONSENT: (
        "Wait for clear agreement to the consent prompt. A bare 'why?' after the disclosure "
        "asks why the audio or transcript is kept. Use answer_caller for any question, then "
        "return to the screening. If they say they have a question without asking it, "
        "invite it and wait for them. If they agree, use accept_screening. The service "
        "asks for consent after each answer, so leave consent out of your wording. "
        "If they say they can't talk now, use leave_before_start with "
        "candidate_unavailable."
    ),
    Node.QUESTION: (
        "The active question and candidate evidence are in service progress. For an answer, "
        "review all evidence together, including prior follow-up replies. Ask only for a missing "
        "detail while budget remains. If unheard_follow_up is set, the caller kept talking over "
        "that follow-up and never heard it, so their words continue the same answer. First check "
        "whether candidate_evidence now gives every detail it asks for. If it does, do not ask it "
        "again; use resolve_answer. If a detail is still missing, use ask_follow_up for only that "
        "detail. "
        "If caller_went_quiet is true, they finished speaking and are waiting for you. "
        "When usable, resolve_answer and invite final detail. "
        "When revisiting_question is true, add new details to the active answer. If the latest "
        "turn adds evidence and says they are done, assess the addition and use resolve_answer. "
        "Earlier requests to switch questions have already been handled. "
        "If they ask to move on, use answered if they gave an answer, otherwise mark skipped. "
        "If you cannot get a usable answer within the allowance, use insufficient. "
        "Repeat the question only if requested or it did not play fully."
    ),
    Node.FOLLOW_UP: "Wait for the caller's reply to the follow-up for the same question.",
    Node.COMPLETION: (
        "Keep listening to additions for the same question. Ask again after a substantive "
        "addition. Use confirm_answer when the caller declines the heard invitation. Use "
        "advance_question for an explicit request to move to the next question."
    ),
    Node.STOP: "The caller was asked whether to end the screening. Confirm or resume the question. "
    "'No' or 'continue' means they want to carry on.",
    Node.RECRUITER: "The caller was asked whether to record an HR request. Confirm or resume. "
    "'No' or 'continue' means they want to carry on with the screening.",
    Node.GUARD: "A warning was issued. Continue at the previous conversation stage.",
    Node.CLOSE: "The screening has ended.",
}


TOOL_SCHEMAS: dict[str, tuple[type[Contract], str]] = {
    "confirm_identity": (
        IdentityCheck,
        "Use immediately when the caller confirms their identity, e.g. 'Yes, this is Asha.' "
        "Never use it for a voicemail or automated greeting, or when they say they can't talk now. "
        "Thank them once in acknowledgement. Do not invite questions or ask them to verify again. "
        "The service then gives the time and recording notice and asks for consent. If the same "
        "reply also asks something, set caller_asked_question and leave acknowledgement empty.",
    ),
    "accept_screening": (
        OpeningCheck,
        "The caller explicitly agreed after the full consent prompt. Acknowledge briefly. "
        "The service introduces question one.",
    ),
    "repeat_opening": (
        Contract,
        "Repeat only if the caller requests it, opening_prompt_delivered is false, or a voicemail "
        "or automated greeting answered instead of a person. "
        "A clear yes or no to the completed prompt needs the appropriate decision tool.",
    ),
    "answer_caller": (
        AnswerCaller,
        "Only when the caller asks or objects to something that is not about the meaning of the "
        "active question, such as 'I already answered this last time': the screening, its "
        "order, format, timing or progress, recording and "
        "transcripts, the company "
        "or the role. An answer to your question, or agreeing to go ahead, is not a question. "
        "Requests to do something, such as going back, skipping, stopping or talking "
        "to HR, have their own tools.",
    ),
    "leave_before_start": (
        OpeningExit,
        "Use candidate_unavailable the first time they ask to reschedule, say they can't talk now, "
        "or want another time, even if they also confirmed who they are. Use declined for refusal "
        "of consent or wrong_person if they say the named candidate did not answer. The service "
        "gives the reason and rebooking advice.",
    ),
    "leave_screening": (
        ScreeningExit,
        "The caller explicitly needs to reschedule by email or a different person took over.",
    ),
    "select_language": (
        LanguageChoice,
        "Handle requests to switch languages or ask which ones are available. Use options "
        "when there is no requested target, or unsupported for a specific unsupported language. "
        "Always report the caller's target in requested_language. For 'make it Hindi', set hi-IN "
        "even if the screening can only continue in English. "
        "Use allowed_languages and active_language to set reply_for. Write one natural sentence "
        "in wording, in the target language for switched and the active language otherwise. "
        "For an unavailable language, name the allowed choices. Phrase it for this caller turn. "
        "When English is the only configured language, say explicitly that only English "
        "is available. "
        "Use different wording from last_language_wording. The service resumes the question, so "
        "leave out the question and avoid asking permission to proceed.",
    ),
    "withdraw_consent": (
        Contract,
        "The caller expressly withdraws consent or asks to stop recording.",
    ),
    "policy_warning": (
        PolicyWarning,
        "Flag clear coaching, an unrelated request, or an attempt to bypass rules. A wrong "
        "answer, company question, or request for clarification stays on topic. Write a short "
        "courteous redirect in wording and keep the current question open. Vary it from "
        "last_warning_wording based on this turn. One complete "
        "sentence. Avoid restating the off-topic request or the interview question.",
    ),
    "resolve_answer": (
        Answer,
        "Use the active position and assess all recorded answer turns together. The service "
        "attaches their transcript references. Use this when the caller says their active answer "
        "is complete and the evidence supports it. "
        "For a partial answer use insufficient and include a neutral follow_up when budget allows. "
        "Use no_answer only when the caller gave no substantive answer. "
        "Use acknowledgement to ask whether they want to add anything to this question. When "
        "renewing the invitation after new details, phrase it differently from the last reply. "
        "they decline the heard invitation, use confirm_answer. If any part of the latest turn "
        "explicitly asks for the next question, use advance_question, even if they answered first.",
    ),
    "continue_answer": (
        ContinueAnswer,
        "Use only when the candidate is still explaining or explicitly says they have more to add. "
        "If they say 'that's all', 'I finished', or have no more details, respond to the completed "
        "thought with ask_follow_up for a thin answer or resolve_answer for a usable answer. "
        "An optional acknowledgement can invite them to continue briefly. Keep the same "
        "question open and leave the follow-up allowance unchanged.",
    ),
    "skip_question": (
        Contract,
        "Use only when the caller explicitly asks to skip the active question without giving a "
        "substantive answer. For an answered question, use advance_question.",
    ),
    "confirm_answer": (
        ConfirmAnswer,
        "Use after the candidate clearly declines the invitation to add details, such as 'No, "
        "nothing else to add', even if they asked to hear the answer or had a side question in "
        "between. Quote the refusal. If they add any new answer content, use resolve_answer to "
        "ask again, even if they also say the answer is complete. Preserve their existing answer.",
    ),
    "advance_question": (
        AdvanceQuestion,
        "Use when the latest caller asks for the next question or says they have nothing more to "
        "add, such as 'Nothing else, next question'. Quote those exact words in request. "
        "A statement like 'That's all I've thought of so far' or "
        "'I finished my answer' does not request advancement. Ask a follow-up if the answer "
        "is thin, or invite additions if it is usable. When it is the last question, a clear "
        "request to finish after their answer also qualifies. In 'I'd test recall. Next question, "
        "please.', quote 'Next question, please.' and keep their answer.",
    ),
    "ask_follow_up": (
        FollowUp,
        "Ask a neutral question for one missing detail, up to two per question.",
    ),
    "check_answer": (
        AnswerLookup,
        "Look up a previously given answer when the caller asks if it was captured, or asks to "
        "hear it. Copy the exact request. 'I'd also include source citations' adds answer "
        "evidence and does not request a lookup. For read_back, use reply_to_question with "
        "read_back_answer based on the result. "
        "For a capture check, set acknowledgement to a brief, natural confirmation without "
        "recapping the answer. The service speaks it only if the answer exists. "
        "For completion of the active answer, assess the evidence already in service_progress "
        "and use resolve_answer.",
    ),
    "revisit_question": (
        RevisitQuestion,
        "Return to the question the caller explicitly wants to revisit, including a confirmed "
        "answer they want to expand. Set position to that destination from "
        "service_progress.revisit_targets. For 'the previous question', use "
        "service_progress.previous_question_position. Read recent caller turns together if "
        "they name the target in one turn and say 'to elaborate' in the next. Additions to the "
        "active question belong to resolve_answer or continue_answer.",
    ),
    "reply_to_question": (
        ScreenReply,
        "Handle the caller's question about the active wording or follow-up. If confused, use "
        "clarify with a simpler restatement of only the part they missed. Repeat verbatim only "
        "on request. Use clarify_navigation with a short question when the requested destination "
        "is unclear. Use decline_hint with your own brief wording if explaining the term would "
        "reveal the answer. Use "
        "read_back_answer only after a requested check_answer readback, with a grounded summary.",
    ),
    "request_stop": (
        Contract,
        "Confirm an explicit request to stop. Use resolve_answer when done adding details.",
    ),
    "request_recruiter": (
        Contract,
        "Confirm an explicit request to speak to a recruiter or another person, such as 'Can I "
        "talk to someone from HR?'. Asking for a different question is not such a request.",
    ),
    "confirm_exit": (
        ConfirmedExit,
        "Record the caller's answer to the question they were just asked about ending or HR.",
    ),
}

OPENING_TOOLS = (
    "repeat_opening",
    "answer_caller",
    "leave_before_start",
    "select_language",
    "policy_warning",
    "withdraw_consent",
)
CONSENT_TOOLS = (
    "request_recruiter",
    *OPENING_TOOLS,
)
QUESTION_TOOLS = (
    "resolve_answer",
    "skip_question",
    "advance_question",
    "continue_answer",
    "ask_follow_up",
    "check_answer",
    "revisit_question",
    "reply_to_question",
    "answer_caller",
    "request_stop",
    "request_recruiter",
    "leave_screening",
    "select_language",
    "policy_warning",
    "withdraw_consent",
)
NODE_TOOLS = {
    Node.IDENTITY: ("confirm_identity", *OPENING_TOOLS),
    Node.CONSENT: ("accept_screening", *CONSENT_TOOLS),
    Node.QUESTION: QUESTION_TOOLS,
    Node.COMPLETION: ("confirm_answer", *QUESTION_TOOLS),
    Node.STOP: ("confirm_exit", "withdraw_consent", "policy_warning", "answer_caller"),
    Node.RECRUITER: (
        "confirm_exit",
        "withdraw_consent",
        "policy_warning",
        "answer_caller",
    ),
}
