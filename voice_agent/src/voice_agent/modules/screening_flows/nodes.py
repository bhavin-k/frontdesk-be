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
    GENERAL = "general_questions"
    QUESTION = "screen_question"
    FOLLOW_UP = "follow_up"
    COMPLETION = "finish_answer"
    STOP = "confirm_stop"
    RECRUITER = "confirm_recruiter"
    GUARD = "policy_guard"
    CLOSE = "close_call"


class SayCompany(Contract):
    fact_number: int = Field(
        ge=0,
        description="Exact matching company_facts number. Use 0 when there is no matching fact.",
    )
    caller_has_question: bool = True
    refocus: ShortText | None = Field(default=None, max_length=140)


class ExplainProcess(Contract):
    topic: Literal[
        "evaluation",
        "capture",
        "review",
        "declining_or_stopping",
        "privacy_policy",
        "question_purpose",
        "identity",
    ]
    wording: ShortText | None = Field(default=None, max_length=280)


class DescribeScreening(Contract):
    topic: Literal["format", "timing", "format_and_timing"] = Field(
        description="Select only the topic asked. Use format_and_timing if they ask both."
    )
    wording: ShortText = Field(
        max_length=240,
        description="A direct reply. Include [screening_duration] or [remaining_time] for timing.",
    )


class OpeningCheck(Contract):
    acknowledgement: ShortText | None = Field(default=None, max_length=90)


class IdentityCheck(OpeningCheck):
    general_intro: ShortText | None = Field(
        default=None,
        max_length=150,
        description="Optional short invitation for questions. No greeting or identity recheck.",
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
    transition: ShortText | None = Field(
        default=None,
        max_length=120,
        description="A brief, natural bridge. The service announces and reads the next question.",
    )
    farewell: ShortText | None = Field(default=None, max_length=180)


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


class DescribeProgress(Contract):
    scope: Literal["position", "remaining_questions", "remaining_time", "summary"] = "position"
    wording: ShortText = Field(
        max_length=240,
        description=(
            "Answer in your own words using the exact facts from service_progress. "
            "You can use [question_number], [question_count], [remaining_questions], "
            "or [remaining_time] for the service to fill in. Answer every part of the progress "
            "question only. Do not ask for additions or offer to repeat the interview question. "
            "Use questions_remaining_after_current when the caller asks how many are left."
        ),
    )


class ContinueAnswer(Contract):
    acknowledgement: ShortText | None = Field(default=None, max_length=100)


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
    ]
    wording: ShortText | None = Field(
        default=None,
        max_length=360,
        description="Two short sentences at most. For readback, summarize without feedback.",
    )


class OpeningExit(Contract):
    reason: Literal["declined", "wrong_person", "candidate_unavailable"]
    farewell: ShortText | None = Field(default=None, max_length=180)


class ConfirmedExit(Contract):
    confirmed: bool | None
    farewell: ShortText | None = Field(default=None, max_length=180)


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
        "asks why the audio or transcript is kept. Use explain_screening_process for that, "
        "describe_screening for question format or timing, and answer_company_question for "
        "company. If they say they can't talk now, use leave_before_start with "
        "candidate_unavailable."
    ),
    Node.GENERAL: (
        "Use describe_screening for question types and timing, and explain_screening_process for "
        "consent or transcript questions. Answer company questions with an approved fact. "
        "Use fact_number 0 if no fact answers it. When the caller is ready, return_to_consent. "
        "If they say they can't talk now, use leave_before_start with candidate_unavailable."
    ),
    Node.QUESTION: (
        "The active question and candidate evidence are in service progress. For an answer, "
        "review all evidence together, including prior follow-up replies. Ask only for a missing "
        "detail while budget remains. When usable, resolve_answer and invite final detail. "
        "When revisiting_question is true, add new details to the active answer. If the latest "
        "turn adds evidence and says they are done, assess the addition and use resolve_answer. "
        "Earlier requests to switch questions have already been handled. "
        "If they ask to move on, use answered if they gave an answer, otherwise mark skipped. "
        "If you cannot get a usable answer within the allowance, use insufficient. "
        "Use describe_screening for questions about format or per-question timing. "
        "Repeat the question only if requested or it did not play fully."
    ),
    Node.FOLLOW_UP: "Wait for the caller's reply to the follow-up for the same question.",
    Node.COMPLETION: (
        "Keep listening to additions for the same question. Ask again after a substantive "
        "addition. Use confirm_answer when the caller declines the heard invitation. Use "
        "advance_question for an explicit request to move to the next question."
    ),
    Node.STOP: "The caller was asked whether to end the screening. Confirm or resume the question.",
    Node.RECRUITER: "The caller was asked whether to record an HR request. Confirm or resume.",
    Node.GUARD: "A warning was issued. Continue at the previous conversation stage.",
    Node.CLOSE: "The screening has ended.",
}


TOOL_SCHEMAS: dict[str, tuple[type[Contract], str]] = {
    "confirm_identity": (
        IdentityCheck,
        "Use immediately when the caller confirms their identity, e.g. 'Yes, this is Asha.' "
        "Never use it for a voicemail or automated greeting, or when they say they can't talk now. "
        "Thank them once. If you add an invitation for questions, keep it separate and short. "
        "Identity is now confirmed, so do not ask them to verify again.",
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
    "describe_screening": (
        DescribeScreening,
        "Answer questions about the type or number of interview questions, the total time, or "
        "time for each question. Use question_mix and screening_timing to write a short, direct "
        "reply in wording. Address just what the caller asked. If a category has zero questions, "
        "do not call it a mix. For timing, a null per_question_limit_seconds means one shared "
        "timer with no separate time per question. Don't divide time into equal slices. "
        "Write [screening_duration] for total time or [remaining_time] for time left after the "
        "timer starts. The service fills in those durations, so do not write time values yourself. "
        "Keep the interview questions, answers and rubrics private.",
    ),
    "explain_screening_process": (
        ExplainProcess,
        "Answer a good-faith question about the screening, recording, transcript, consent, "
        "review, identity check, or why the current question was asked. Use only "
        "screening_process_facts. "
        "For question types or time per question, use describe_screening instead. "
        "Use evaluation whenever they ask why recordings or transcripts are kept. Use "
        "declining_or_stopping only for an explicit question about saying no or stopping. Draft "
        "a short natural reply. Use privacy_policy for detailed access, retention, "
        "or data-handling policies the service cannot confirm.",
    ),
    "answer_company_question": (
        SayCompany,
        "Answer a question about the employer, team, or work location, including 'Where is the "
        "team based?'. Copy the matching fact_number from company_facts. Use 0 only when no "
        "approved fact answers the exact question. An office location cannot answer a question "
        "about remote work or company size. Set caller_has_question false if they just "
        "asked to pose a question. At the limit write a short refocus back to screening.",
    ),
    "return_to_consent": (
        Contract,
        "The caller is done with company questions and wants to continue.",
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
        "Use only when the latest caller explicitly requests the next question. Quote those "
        "exact words in request. A statement like 'That's all I've thought of so far' or "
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
    "describe_progress": (
        DescribeProgress,
        "Use when asked which question is active, how many questions are left or if this is the "
        "last one, or how much interview time remains. Select the matching scope, or summary for "
        "a combined request. For 'Which question and how many are left?', include both the "
        "active position and the number after it. Write a brief, natural reply using the facts "
        "the caller asked about. If they ask whether this is the last question, answer "
        "directly from questions_remaining_after_current. "
        "Leave the candidate on their current question. For the planned "
        "duration or any question-specific time limit, use describe_screening.",
    ),
    "revisit_question": (
        RevisitQuestion,
        "Return to the question the caller explicitly wants to revisit, including a confirmed "
        "answer they want to expand. Set position to that destination from "
        "service_progress.revisit_targets. For 'the previous question', use "
        "service_progress.previous_question_position. Read recent caller turns together if "
        "they name the target in one turn and say 'to elaborate' in the next. Additions to the "
        "active question belong to resolve_answer or continue_answer. Use "
        "describe_progress for questions about the active position.",
    ),
    "reply_to_question": (
        ScreenReply,
        "Handle the caller's question about the active wording or follow-up. If confused, use "
        "clarify with a simpler restatement of only the part they missed. Repeat verbatim only "
        "on request. Use clarify_navigation with a short question when the requested destination "
        "is unclear. Use decline_hint with your own brief wording if explaining the term would "
        "reveal the answer. Use "
        "describe_screening for time limits, even when they ask about the current question. Use "
        "read_back_answer only after a requested check_answer readback, with a grounded summary.",
    ),
    "request_stop": (
        Contract,
        "Confirm an explicit request to stop. Use resolve_answer when done adding details.",
    ),
    "request_recruiter": (
        Contract,
        "Confirm an explicit request to speak to a recruiter or another person.",
    ),
    "confirm_exit": (
        ConfirmedExit,
        "Confirm the service's exact request. Use null if the caller's reply is unclear.",
    ),
}

OPENING_TOOLS = (
    "repeat_opening",
    "explain_screening_process",
    "leave_before_start",
    "select_language",
    "policy_warning",
    "withdraw_consent",
)
CONSENT_TOOLS = (
    "answer_company_question",
    "describe_screening",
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
    "describe_screening",
    "describe_progress",
    "revisit_question",
    "reply_to_question",
    "answer_company_question",
    "explain_screening_process",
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
    Node.GENERAL: ("return_to_consent", *CONSENT_TOOLS),
    Node.QUESTION: QUESTION_TOOLS,
    Node.COMPLETION: ("confirm_answer", *QUESTION_TOOLS),
    Node.STOP: ("confirm_exit", "withdraw_consent", "policy_warning", "explain_screening_process"),
    Node.RECRUITER: (
        "confirm_exit",
        "withdraw_consent",
        "policy_warning",
        "explain_screening_process",
    ),
}
