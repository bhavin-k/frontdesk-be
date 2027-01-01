"""Ground candidate-facing explanations in the actual screening process."""

from voice_agent.modules.screening.session import Phase, ScreeningSession
from voice_agent.modules.screening_flows.nodes import ExplainProcess


def screening_process_facts(session: ScreeningSession) -> dict[str, object]:
    """Give the response model the facts it may use for process questions."""
    return {
        "keeps_transcript": True,
        "records_audio": session.snapshot.config.record_audio,
        "evaluation": (
            "The transcript preserves what the candidate said so the screening answers can be "
            "evaluated accurately. The screening result is available for recruiter review."
        ),
        "consent": "The candidate can decline or ask to stop during the call.",
        "identity": "Check that the call reached the person scheduled for the interview.",
        "privacy_policy": (
            "Refer exact access permissions, retention periods, and other data policies to the "
            "recruiter. Do not guess a team, named reviewer, or policy."
        ),
    }


def explain_process(session: ScreeningSession, action: ExplainProcess) -> str:
    """Use natural phrasing for evaluation and service-owned replies for sensitive facts."""
    hindi = session.hindi
    match action.topic:
        case "identity":
            return (
                f"मैं पुष्टि कर {session.am_doing} कि कॉल सही व्यक्ति तक पहुँची है।"
                if hindi
                else "I'm making sure I reached the person scheduled for the screening."
            )
        case "evaluation" | "review":
            return action.wording or (
                "हम लिखित विवरण रखते हैं ताकि आपके जवाबों का सही मूल्यांकन हो सके और रिक्रूटर परिणाम देख सकें।"
                if hindi
                else "We keep a transcript so we can evaluate your answers accurately and "
                "your recruiter can review the screening result."
            )
        case "capture":
            if session.snapshot.config.record_audio:
                if session.in_opening:
                    return (
                        "अगर आप आगे बढ़ने के लिए सहमत हैं, तो हम कॉल की रिकॉर्डिंग और लिखित विवरण रखेंगे।"
                        if hindi
                        else "If you agree, we'll keep the audio and a written transcript."
                    )
                return (
                    "मूल्यांकन के लिए हम कॉल की रिकॉर्डिंग और लिखित विवरण रखते हैं।"
                    if hindi
                    else "We keep the audio and a written transcript for evaluation."
                )
            return (
                "मूल्यांकन के लिए हम सिर्फ़ लिखित विवरण रखते हैं। कॉल रिकॉर्ड नहीं की जाती।"
                if hindi
                else "We keep a written transcript for evaluation, without an audio recording."
            )
        case "declining_or_stopping":
            return action.wording or (
                "आगे बढ़ना आपकी मर्ज़ी है। आप मना कर सकते हैं या कभी भी रुकने को कह सकते हैं।"
                if hindi
                else "It's your choice. You can decline or ask to stop at any time."
            )
        case "question_purpose" if session.phase is Phase.SCREENING:
            return action.wording or (
                "इस सवाल से हमें आपके अनुभव और काम करने का तरीका समझने में मदद मिलती है।"
                if hindi
                else "It helps us understand your experience and how you'd approach the work."
            )
        case "question_purpose":
            return (
                "स्क्रीनिंग से हमें इस भूमिका के लिए आपका अनुभव समझने में मदद मिलती है।"
                if hindi
                else "The screening helps us understand your experience for this role."
            )
        case "privacy_policy":
            return (
                "इस नीति की पुष्टि के लिए कृपया अपने रिक्रूटर से पूछें।"
                if hindi
                else "Your recruiter can confirm that policy for you."
            )
