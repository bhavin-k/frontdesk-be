"""Handle slow and missing model replies without losing the current question."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress

from pipecat.processors.aggregators.llm_context import LLMContext

from voice_agent.modules.screening.session import Phase, ScreeningSession

logger = logging.getLogger(__name__)
RP_ACK_DELAY_SECONDS = 1.25
RP_REPLY_TIMEOUT_SECONDS = 5.0
RP_ANSWER_REVIEW_GRACE_SECONDS = 3.0


class ScreeningReplies:
    """Allow one wait prompt, one repair, and a spoken fallback per caller turn."""

    def __init__(
        self,
        session: ScreeningSession,
        acknowledge: Callable[[int], Awaitable[None]],
        retry: Callable[[LLMContext], Awaitable[None]],
        speak: Callable[[str], Awaitable[None]],
    ) -> None:
        self.session, self.acknowledge, self.retry, self.speak = session, acknowledge, retry, speak
        self._turn: int | None = None
        self._context: LLMContext | None = None
        self._watch: asyncio.Task[None] | None = None
        self._retried = False

    def start(self, context: LLMContext) -> None:
        """Watch the current committed turn without extending it on retries."""
        self._context = context
        if self._turn == self.session.turn:
            return
        if self._watch:
            self._watch.cancel()
        self._turn = self.session.turn
        self._retried = False
        self.session.response_pending = True
        self._watch = asyncio.create_task(self._timeout(self._turn))

    def _still_pending(self, turn: int) -> bool:
        return (
            self.session.turn == turn
            and self.session.phase is not Phase.ENDING
            and self.session.response_pending
            and not self.session.finishing_answer
            and not self.session.tool_pending
        )

    async def no_action(self, turn: int) -> None:
        """Retry a model reply that finished without a screening tool."""
        if not self._still_pending(turn) or self.session.caller_speaking:
            return
        if self._retried or self._context is None:
            await self._recover(turn, "no_tool_after_retry")
            return
        self._retried = True
        logger.info(
            "screening_reply_retry",
            extra={"attempt_id": str(self.session.attempt.id), "reason": "no_tool_action"},
        )
        await self.retry(self._context)

    async def _timeout(self, turn: int) -> None:
        await asyncio.sleep(RP_ACK_DELAY_SECONDS)
        await self.acknowledge(turn)
        await asyncio.sleep(RP_REPLY_TIMEOUT_SECONDS - RP_ACK_DELAY_SECONDS)
        if self._still_pending(turn) and self.session.reviewed_answer_this_turn:
            await asyncio.sleep(RP_ANSWER_REVIEW_GRACE_SECONDS)
        await self._recover(turn, "reply_deadline")

    async def _recover(self, turn: int, reason: str) -> None:
        if not self._still_pending(turn) or self.session.caller_speaking:
            return
        self.session.response_pending = False
        opening = self.session.in_opening
        if not self.session.reply_to_caller(during_opening=opening):
            return
        logger.info(
            "screening_reply_fallback",
            extra={"attempt_id": str(self.session.attempt.id), "reason": reason},
        )
        if opening:
            await self.speak(self.session.opening_prompt())
            return
        await self.speak(
            "माफ़ कीजिए, आख़िरी बात छूट गई। क्या आप उसे फिर से कह सकते हैं?"
            if self.session.hindi
            else "I missed that last part. Could you say it again?"
        )

    async def stop(self) -> None:
        """Cancel outstanding recovery when the call closes."""
        if self._watch:
            self._watch.cancel()
            with suppress(asyncio.CancelledError):
                await self._watch
