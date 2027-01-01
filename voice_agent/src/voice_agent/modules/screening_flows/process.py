"""Ground candidate-facing explanations in the actual screening process."""

from voice_agent.modules.screening.session import ScreeningSession


def screening_process_facts(session: ScreeningSession) -> dict[str, object]:
    """Give the response model the facts it may use for process questions."""
    return {
        "what_is_kept": (
            "The audio recording and a written transcript."
            if session.snapshot.config.record_audio
            else "A written transcript only. The audio is not recorded."
        ),
        "evaluation": (
            "The transcript preserves what the candidate said so the screening answers can be "
            "evaluated accurately. The screening result is available for recruiter review."
        ),
        "consent": "The candidate can decline or ask to stop during the call.",
        "identity": "Check that the call reached the person scheduled for the interview.",
        "privacy_policy": (
            "Who can listen to or read it, and how long it is kept, is not known here. The "
            "recruiter can tell them. Do not guess a team, named reviewer, or policy."
        ),
    }
