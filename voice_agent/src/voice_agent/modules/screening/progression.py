"""Constrain live speech to validated screening actions."""

from collections.abc import Awaitable, Callable

from pipecat.frames.frames import (
    Frame,
    FunctionCallsStartedFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from voice_agent.modules.screening.media import WaitPromptFrame
from voice_agent.modules.screening.session import ScreeningSession

QUESTION_ORDINALS = [
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
    "ninth",
    "tenth",
    "eleventh",
    "twelfth",
    "thirteenth",
    "fourteenth",
    "fifteenth",
    "sixteenth",
    "seventeenth",
    "eighteenth",
    "nineteenth",
    "twentieth",
    "twenty-first",
    "twenty-second",
    "twenty-third",
    "twenty-fourth",
    "twenty-fifth",
    "twenty-sixth",
    "twenty-seventh",
    "twenty-eighth",
    "twenty-ninth",
    "thirtieth",
]


class ScreeningSpeech(FrameProcessor):
    """Allow only speech produced by validated call actions."""

    def __init__(
        self, session: ScreeningSession, no_action: Callable[[int], Awaitable[None]]
    ) -> None:
        # FunctionCallsStartedFrame otherwise jumps ahead of the response-start frame in the queue.
        super().__init__(enable_direct_mode=True)
        self.session = session
        self.no_action = no_action
        self._response_turn: int | None = None
        self._tool_started = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Keep unsolicited model text and superseded acknowledgements out of TTS."""
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, LLMFullResponseStartFrame):
                self._response_turn = self.session.turn
                self._tool_started = False
            elif isinstance(frame, FunctionCallsStartedFrame):
                self._tool_started = True
            elif isinstance(frame, LLMFullResponseEndFrame):
                turn = self._response_turn
                self._response_turn = None
                if turn is not None and not self._tool_started:
                    await self.no_action(turn)
            if isinstance(frame, LLMTextFrame):
                return
            if isinstance(frame, WaitPromptFrame) and not self.session.waiting_for_reply(
                frame.turn
            ):
                return
        await self.push_frame(frame, direction)
