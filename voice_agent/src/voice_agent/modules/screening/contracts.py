"""Validated inputs, tool arguments and structured grading contracts."""

from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
)

from voice_agent.core.config import DEFAULT_TTS_PACE, ProviderName, ReasoningEffort

type Language = Literal["en-IN", "hi-IN"]


def unique_languages(languages: list[Language]) -> list[Language]:
    """Reject duplicate entries in the configured language list."""
    if len(languages) != len(set(languages)):
        raise ValueError("Allowed languages must be unique.")
    return languages


type AllowedLanguages = Annotated[
    list[Language], Field(min_length=1, max_length=2), AfterValidator(unique_languages)
]
type AnswerValue = str | StrictInt | StrictBool
type AnswerStatus = Literal["answered", "skipped", "no_answer", "insufficient", "needs_review"]
type Outcome = Literal[
    "completed",
    "no_answer",
    "busy",
    "voicemail",
    "callback_requested",
    "disconnected",
    "declined",
    "wrong_person",
    "human_requested",
    "consent_withdrawn",
    "timeout",
    "failed",
]
type ShortText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]
SUMMARY_LIMIT = 4000
type LongText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=SUMMARY_LIMIT)
]


class Contract(BaseModel):
    """Reject unexpected fields at service boundaries."""

    model_config = ConfigDict(extra="forbid")


class RubricCriterion(Contract):
    """A bounded amount of credit for one criterion."""

    description: ShortText
    points: int = Field(gt=0, le=100)


class Question(Contract):
    """The snapshot of one ordered question."""

    position: int = Field(gt=0, le=30)
    prompt_text: ShortText
    category: Literal["technical", "general"]
    answer_type: Literal["text", "integer", "yes_no"]
    rubric: list[RubricCriterion] = Field(min_length=1, max_length=8)
    required: bool = True
    allow_follow_up: bool = False


class ScreeningFixture(Contract):
    """Fictional inputs used as a source for testing a real screening workflow."""

    candidate_name: ShortText
    company: ShortText
    role_title: ShortText
    jd_summary: LongText
    joining_policy: ShortText | None = None
    resume_summary: LongText
    company_facts: list[ShortText] = Field(default_factory=list, max_length=12)
    recruiter_instructions: Annotated[str, StringConstraints(max_length=600)] = ""
    language: Language = "en-IN"
    allowed_languages: AllowedLanguages | None = None
    questions: list[Question] = Field(min_length=1, max_length=30)
    duration_seconds: int = Field(default=1800, ge=30, le=1800)

    def validate_order(self) -> None:
        """Keep positions contiguous and set the interview order before publishing it."""
        if [question.position for question in self.questions] != list(
            range(1, len(self.questions) + 1)
        ):
            raise ValueError("Fixture question positions must start at 1 and be contiguous.")


class FrozenConfig(Contract):
    """The small versioned configuration copied onto the screening row."""

    candidate_name: ShortText
    company: ShortText
    role_title: ShortText
    jd_summary: LongText
    joining_policy: ShortText | None = None
    resume_summary: LongText
    company_facts: list[ShortText]
    recruiter_instructions: str = Field(max_length=600)
    allowed_languages: AllowedLanguages | None = None
    voice: str = Field(min_length=1, max_length=128)
    tts_provider: ProviderName = "sarvam"
    rp_provider: ProviderName = "sarvam"
    stt_provider: ProviderName = "sarvam"
    frp_provider: ProviderName = "sarvam"
    grader_provider: ProviderName = "sarvam"
    rp_reasoning: ReasoningEffort | None = None
    frp_reasoning: ReasoningEffort | None = None
    grader_reasoning: ReasoningEffort | None = None
    tts_pace: float = Field(default=DEFAULT_TTS_PACE, ge=0.6, le=1.5)
    duration_seconds: int = Field(ge=30, le=1800)
    prompt_versions: dict[str, str]
    models: dict[str, str]
    acknowledgement_version: str | None = None
    record_audio: bool = False

    @field_validator("jd_summary", "resume_summary", mode="before")
    @classmethod
    def limit_legacy_summary(cls, value: object) -> object:
        """Older ATS bookings stored up to 8,000 characters per summary."""
        return value[:SUMMARY_LIMIT] if isinstance(value, str) else value


class Attempt(Contract):
    """A persisted outbound attempt and its screening identity."""

    id: UUID
    tenant_id: UUID
    screening_id: UUID
    booking_id: UUID
    to_phone_e164: str
    status: str
    attempt_kind: Literal["initial", "no_answer_retry", "reconnect"] = "initial"
    outcome: Outcome | None = None
    provider_call_id: str | None = None
    provider_request_id: str | None = None
    dialed_at: datetime | None = None
    answered_at: datetime | None = None
    ended_at: datetime | None = None


class FrozenScreening(Contract):
    """Inputs the voice pipeline can read for a single call."""

    config: FrozenConfig
    language: Language
    questions: list[Question]
    resolved_positions: set[int] = Field(default_factory=set)
    confirmed_positions: set[int] = Field(default_factory=set)


class QuestionResolution(Contract):
    """The model's decision to close the current question without an answer payload."""

    position: int = Field(gt=0, le=30)
    status: Literal["answered", "skipped", "no_answer", "insufficient"]


class QuestionProgress(QuestionResolution):
    """Durable workflow state with references to the candidate's transcript."""

    evidence_turns: list[int] = Field(default_factory=list)


class AnswerEvidence(Contract):
    """A stored candidate utterance and its transcript reference."""

    turn: int
    text: str


class ResolvedQuestion(QuestionProgress):
    """The question and attempt needed to process live progress after the call."""

    question: Question
    attempt_id: UUID


class CloseReason(StrEnum):
    """Candidate-facing reasons the model may request to close."""

    FINISHED = "finished"
    DECLINED = "declined"
    CANDIDATE_ENDED = "candidate_ended"
    UNAVAILABLE = "candidate_unavailable"
    WRONG_PERSON = "wrong_person"
    RECRUITER = "recruiter_requested"
    INACTIVITY = "inactivity"
    OPENING_TIMEOUT = "opening_timeout"
    TIME_LIMIT = "time_limit"
    CALL_TIME_LIMIT = "call_time_limit"
    CONSENT_WITHDRAWN = "consent_withdrawn"
    OFF_TOPIC_LIMIT = "off_topic_limit"
    LANGUAGE_UNAVAILABLE = "language_unavailable"


class OpeningConfirmation(Contract):
    """Identify the gate the candidate just confirmed in their own words."""

    gate: Literal["identity", "willingness"]
    opening_transition: ShortText | None = Field(default=None, max_length=120)


class FollowUp(Contract):
    """One clarification or request for an example for the current question."""

    position: int = Field(gt=0, le=30)
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]


class EndCall(Contract):
    """Arguments accepted by the close tool."""

    reason: CloseReason
    recruiter_confirmed: StrictBool = False
    stop_confirmed: StrictBool = False


class TranscriptTurn(Contract):
    """A timestamped final utterance for the call record."""

    sequence_no: int = Field(gt=0)
    speaker: Literal["candidate", "agent"]
    spoken_at: datetime
    turn_text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    interrupted: bool = False


class GradeProposal(Contract):
    """Per-criterion awards and evidence produced by the grading provider."""

    position: int
    status: AnswerStatus = Field(
        description="Assess the transcript independently. Use answered for usable partial credit."
    )
    awards: list[int]
    reason: ShortText = Field(
        description="Explain the awarded points using specific candidate evidence."
    )
    evidence_turns: list[int] = Field(
        description="Exact sequence numbers from allowed_evidence_turns."
    )
    answer_value: AnswerValue | None = Field(
        description=(
            "When extract_answer is true, extract a typed value from the candidate's transcript. "
            "Return null for a saved answer or if the transcript contains no usable answer."
        )
    )
    answer_date: date | None = Field(
        strict=True,
        description="Confirmed calendar date in India (YYYY-MM-DD), otherwise null.",
    )


class ProposedGrades(Contract):
    """Schema used for the post-call provider response."""

    grades: list[GradeProposal]


class ConfirmedAnswer(Contract):
    """An answered question with transcript evidence and any previously extracted value."""

    question: Question
    value: AnswerValue | None
    attempt_id: UUID
    evidence_turn: int | None = Field(gt=0)
    evidence_turns: list[int] = Field(default_factory=list)


class PartialAnswer(Contract):
    """Recorded turn references for a question that was still open at hangup."""

    position: int = Field(gt=0)
    evidence_turns: list[int] = Field(min_length=1)


class Job(Contract):
    """A leased task in the existing Frontdesk workflow table."""

    id: UUID
    lease_token: UUID
    tenant_id: UUID
    job_type: Literal["dial_attempt", "reconcile_call", "grade_screening"]
    payload: dict[str, str]
    attempt_count: int
    max_attempts: int
    queue_delay_ms: int | None = None
