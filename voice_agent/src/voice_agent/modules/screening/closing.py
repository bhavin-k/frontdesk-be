"""Explain call endings using the service's recorded reason codes."""

from typing import TYPE_CHECKING

from voice_agent.modules.screening.contracts import CloseReason

if TYPE_CHECKING:
    from voice_agent.modules.screening.session import ScreeningSession


CLOSE_REASON_TEXT: dict[str, str] = {
    CloseReason.FINISHED: "The screening reached the end of the approved questions.",
    CloseReason.DECLINED: "The candidate declined to start the screening.",
    CloseReason.CANDIDATE_ENDED: "The candidate confirmed they wanted to stop the screening.",
    CloseReason.UNAVAILABLE: "The candidate asked for another time and was sent a rebooking link.",
    CloseReason.WRONG_PERSON: "A different person answered the call.",
    CloseReason.RECRUITER: "The candidate confirmed they wanted to speak with a recruiter.",
    CloseReason.INACTIVITY: "The caller did not respond after the silence reminders.",
    CloseReason.OPENING_TIMEOUT: "The opening time limit expired before the screening could start.",
    CloseReason.TIME_LIMIT: "The scheduled screening time ran out.",
    CloseReason.CALL_TIME_LIMIT: "The overall call time limit was reached.",
    CloseReason.CONSENT_WITHDRAWN: "The caller withdrew consent.",
    CloseReason.OFF_TOPIC_LIMIT: "The call reached the limit for off-topic warnings.",
    CloseReason.LANGUAGE_UNAVAILABLE: "The service could not continue in the selected language.",
}

OUTCOME_TEXT = {
    "completed": "The screening finished.",
    "no_answer": "The screening call went unanswered.",
    "busy": "The destination was busy.",
    "voicemail": "The call reached voicemail.",
    "callback_requested": "The candidate asked to be called at another time.",
    "disconnected": "The call connection closed before the agent recorded a closing reason.",
    "declined": "The candidate declined or stopped the interview.",
    "wrong_person": CLOSE_REASON_TEXT[CloseReason.WRONG_PERSON],
    "human_requested": CLOSE_REASON_TEXT[CloseReason.RECRUITER],
    "timeout": "The call reached a time limit.",
    "failed": "The call could not be completed because a service or carrier error occurred.",
    "voice_setup_failed": "The voice service could not initialize the screening.",
    "provider_credentials_missing": "A configured voice provider credential was unavailable.",
    "voice_pipeline_failed": "A voice pipeline error ended the call.",
}


def close_reason_text(reason: str | None) -> str | None:
    """Describe a terminal result, including attempts written by older versions."""
    if reason is None:
        return None
    return (
        CLOSE_REASON_TEXT.get(reason)
        or OUTCOME_TEXT.get(reason)
        or "The call ended before a more specific reason was recorded."
    )


def flows_goodbye(session: "ScreeningSession", farewell: str | None) -> str:
    """Speak the actual closing reason and keep an optional model-written sign-off."""
    base = session.goodbye()
    hindi = session.hindi
    match session.end_reason:
        case CloseReason.OPENING_TIMEOUT | CloseReason.CALL_TIME_LIMIT if (
            session.screening_started_at is None
        ):
            return (
                "स्क्रीनिंग शुरू होने से पहले हमारा समय पूरा हो गया। आपके समय के लिए धन्यवाद।"
                if hindi
                else "We ran out of time before the screening could start. Thanks for your time."
            )
        case CloseReason.CONSENT_WITHDRAWN:
            if session.snapshot.config.record_audio:
                return (
                    "आपके अनुरोध पर मैंने रिकॉर्डिंग रोक दी है "
                    f"और अब कॉल समाप्त कर {session.am_doing}। धन्यवाद।"
                    if hindi
                    else "I've stopped the recording. I'll end the call now. Thank you."
                )
            prefix = (
                f"आपके अनुरोध पर मैं कॉल समाप्त कर {session.am_doing}।"
                if hindi
                else "I'll end the call as you requested."
            )
        case CloseReason.CANDIDATE_ENDED:
            prefix = (
                "हम आपके अनुरोध पर यहीं रुकते हैं।"
                if hindi
                else "We'll stop the screening here as requested."
            )
        case CloseReason.DECLINED:
            prefix = (
                "आप आगे नहीं बढ़ना चाहते, इसलिए हम यहीं रुकते हैं।"
                if hindi
                else "Since you'd prefer not to start, I'll end the call here."
            )
        case CloseReason.UNAVAILABLE:
            return (
                f"अभी समय ठीक नहीं है, इसलिए मैं कॉल समाप्त कर {session.am_doing}। "
                "हम आपको दूसरा समय चुनने के लिए एक लिंक ईमेल करेंगे।"
                if hindi
                else "Since now isn't a good time, we'll email you a link to pick another time."
            )
        case CloseReason.RECRUITER:
            return (
                f"मैं स्क्रीनिंग यहीं रोक {session.am_doing} "
                f"और एचआर से बात करने का आपका अनुरोध दर्ज कर {session.am_doing}।"
                if hindi
                else "I'll end the screening here and note that you'd like to speak with HR."
            )
        case CloseReason.FINISHED:
            prefix = (
                "स्क्रीनिंग पूरी हो गई है।" if hindi else "That brings us to the end of the screening."
            )
        case _:
            return base
    return f"{prefix} {farewell or base}"
