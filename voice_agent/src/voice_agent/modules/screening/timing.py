"""Keep the spoken time notice tied to the same clock as call expiry."""

from datetime import UTC, datetime
from time import monotonic

from voice_agent.core.config import OPENING_ALLOWANCE_SECONDS, SECONDS_PER_MINUTE
from voice_agent.modules.screening.session import Phase, ScreeningSession

HALF_MINUTE = SECONDS_PER_MINUTE // 2


class ScreeningClock:
    """Track the opening and interview budgets with an optional overall call limit."""

    def __init__(self, session: ScreeningSession, *, total_call_seconds: int | None = None) -> None:
        self.session = session
        self.duration = session.snapshot.config.duration_seconds
        answered = session.attempt.answered_at
        elapsed = max(0, (datetime.now(UTC) - answered).total_seconds()) if answered else 0
        answered_monotonic = monotonic() - elapsed
        self._call_deadline = (
            answered_monotonic + total_call_seconds if total_call_seconds is not None else None
        )
        if session.resume_deadline:
            self._call_deadline = self._bound_deadline(
                monotonic() + (session.resume_deadline - datetime.now(UTC)).total_seconds()
            )
        self.deadline = (
            self._call_deadline
            if self._call_deadline is not None
            else answered_monotonic + OPENING_ALLOWANCE_SECONDS
        )
        self.remind_at = self.duration // (2 * SECONDS_PER_MINUTE) * SECONDS_PER_MINUTE
        self.reminded = False

    def start(self) -> None:
        """Give the candidate the full configured time once the opening is confirmed."""
        self.session.screening_started_at = datetime.now(UTC)
        self.deadline = self._bound_deadline(monotonic() + self.duration)

    def _bound_deadline(self, deadline: float) -> float:
        return min(deadline, self._call_deadline) if self._call_deadline is not None else deadline

    def final_answer_deadline(self, grace_seconds: int) -> float:
        """Give a closing answer time to finish within any overall call limit."""
        return self._bound_deadline(monotonic() + grace_seconds)

    def reached_call_limit(self) -> bool:
        """Distinguish total call expiry from the end of the interview budget."""
        return self._call_deadline is not None and monotonic() >= self._call_deadline

    def remaining(self) -> float:
        """Return seconds left on the configured screening limit."""
        return self.deadline - monotonic()

    def announce(self, text: str) -> str:
        """Prefix a natural reply with the current time left, once per call."""
        remaining = self.remaining()
        if (
            self.reminded
            or self.session.phase is not Phase.SCREENING
            or self.session.screening_started_at is None
            or self.session.caller_speaking
            or not HALF_MINUTE <= remaining <= self.remind_at
        ):
            return text
        self.reminded = True
        minutes = int((remaining + HALF_MINUTE) // SECONDS_PER_MINUTE)
        if self.session.hindi:
            return f"हमारे पास करीब {minutes} मिनट बचे हैं। {text}"
        unit = "minute" if minutes == 1 else "minutes"
        return f"We have about {minutes} {unit} left. {text}"
