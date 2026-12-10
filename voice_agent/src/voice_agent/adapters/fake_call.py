"""Deterministic fixture speech exercising the real screening rules and persistence."""

from voice_agent.modules.screening.contracts import (
    AnswerValue,
    CloseReason,
    OpeningConfirmation,
    QuestionResolution,
)
from voice_agent.modules.screening.session import ScreeningSession


async def run_fake_call(session: ScreeningSession) -> None:
    """Replay a cooperative caller through the same session used by Pipecat."""
    await session.record("agent", session.greeting())
    affirmative = "हाँ" if session.hindi else "yes"
    await session.record("candidate", "This is Asha speaking.")
    session.candidate_turn()
    session.confirm_opening(OpeningConfirmation(gate="identity"))
    await session.record("agent", session.consent_prompt())
    await session.record("candidate", "That works for me. Let's start.")
    session.candidate_turn()
    session.confirm_opening(OpeningConfirmation(gate="willingness"))
    if session.question:
        await session.record("agent", session.question.prompt_text)
    while (question := session.question) is not None:
        value: AnswerValue
        if question.answer_type == "integer":
            value = 2
        elif question.answer_type == "yes_no":
            value = True
        else:
            value = "I added an index and measured p95 before and after the change."
        spoken = affirmative if value is True else str(value)
        session.candidate_turn()
        await session.record("candidate", spoken)
        if (
            await session.resolve(QuestionResolution(position=question.position, status="answered"))
            is not None
        ):
            raise RuntimeError("The scripted fixture could not record its question progress.")
        if session.question:
            await session.record("agent", session.question.prompt_text)
    session.request_close(CloseReason.FINISHED)
    await session.record("agent", session.goodbye())
