"""Track transcript frames and supply the current Flows state to the model."""

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import (
    Frame,
    FunctionCallFromLLM,
    FunctionCallsStartedFrame,
    InterimTranscriptionFrame,
    LLMContextFrame,
    LLMContextUserTurnFrame,
    MetricsFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from voice_agent.modules.screening.media import PlaybackArbiter
from voice_agent.modules.screening.replies import ScreeningReplies
from voice_agent.modules.screening.session import ScreeningSession
from voice_agent.modules.screening_flows.nodes import NODE_TOOLS, Node

if TYPE_CHECKING:
    from voice_agent.modules.screening_flows.conversation import Conversation

logger = logging.getLogger(__name__)
ACTION_PRIORITY = (
    "withdraw_consent",
    "policy_warning",
    "select_language",
    "reply_to_question",
    "revisit_question",
    "answer_caller",
    "skip_question",
    "confirm_answer",
)


async def has_speech(frame: Frame) -> bool:
    """Ignore punctuation-only recognizer placeholders."""
    return not isinstance(frame, (TranscriptionFrame, InterimTranscriptionFrame)) or any(
        character.isalnum() for character in frame.text
    )


def _restrict_revisit(tool: FunctionSchema, positions: list[int]) -> FunctionSchema:
    """Advertise only the valid destinations while keeping the registered Flows handler."""
    if tool.name != "revisit_question":
        return tool
    return FunctionSchema(
        name=tool.name,
        description=tool.description,
        properties={
            **tool.properties,
            "position": {**tool.properties["position"], "enum": positions},
        },
        required=tool.required,
        handler=tool.handler,
    )


class FlowMetrics(BaseObserver):
    """Emit the shared per-attempt metrics without logging candidate speech."""

    def __init__(self, attempt_id: str) -> None:
        super().__init__(observe_every_push=False)
        self.attempt_id = attempt_id

    async def on_push_frame(self, data: FramePushed) -> None:
        if isinstance(data.frame, MetricsFrame):
            for metric in data.frame.data:
                logger.info(
                    "pipecat_metric",
                    extra={
                        "attempt_id": self.attempt_id,
                        "metric_type": type(metric).__name__,
                        "metric": metric.model_dump(mode="json", exclude_none=True),
                    },
                )


class RetryTurnFrame(LLMContextFrame):
    """Request the explicit retry of a turn that already reached the response model."""


class CallerTurnContext(LLMContext):
    """Identify which committed caller turn a model decision belongs to."""

    turn: int
    node: Node
    question_position: int | None


class SharedTurnGuard(FrameProcessor):
    """Admit committed turns and give the RP a fresh, authoritative screening context."""

    def __init__(
        self,
        session: ScreeningSession,
        playback: PlaybackArbiter,
        replies: ScreeningReplies,
    ) -> None:
        super().__init__(name="shared_guard")
        self.session, self.playback, self.replies = session, playback, replies
        self.conversation: Conversation | None = None
        self.decision_context: CallerTurnContext | None = None
        self._last_forwarded_turn: int | None = None
        self._latest_caller_text: str | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Record a committed caller turn before admitting its context."""
        await super().process_frame(frame, direction)
        session = self.session
        if isinstance(frame, UserStartedSpeakingFrame):
            session.caller_speaking = True
        elif isinstance(frame, UserStoppedSpeakingFrame):
            session.awaiting_final_turn = session.caller_speaking
            session.caller_speaking = False
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, LLMContextUserTurnFrame) and not frame.speculation:
                self.playback.utterance_end = monotonic()
                session.candidate_turn()
                self._latest_caller_text = frame.text
                await session.record("candidate", frame.text)
            if isinstance(frame, LLMContextFrame) and not await self.prepare_context(
                frame, caller_turn=True
            ):
                return
        await self.push_frame(frame, direction)

    async def prepare_context(self, frame: LLMContextFrame, *, caller_turn: bool = False) -> bool:
        """Apply the same guard to caller turns and tool-result re-inference."""
        session, conversation = self.session, self.conversation
        if (
            conversation is None
            or not session.turn
            or frame.speculation
            or session.end_reason is not None
            or session.finishing_answer
        ):
            return False
        if caller_turn:
            reopened = conversation.reopened_turn == session.turn
            if (
                self._last_forwarded_turn == session.turn
                and not isinstance(frame, RetryTurnFrame)
                and not reopened
            ):
                return False
            conversation.reopened_turn = None
            if await conversation.resume_after_turn():
                return False
        current = conversation.flow.current_node
        tools = frame.context.tools
        if current is None or not isinstance(tools, ToolsSchema):
            return False
        node = Node(current)
        # A node transition queues a new tool frame before its next inference.
        if {tool.name for tool in tools.standard_tools} != set(NODE_TOOLS.get(node, ())):
            return False
        if caller_turn:
            self._last_forwarded_turn = session.turn
        self.replies.start(frame.context)
        state = conversation.state()
        state["latest_caller_turn"] = self._latest_caller_text
        conversation.flow.state["latest_caller_turn"] = self._latest_caller_text
        state["screening_phase"] = session.phase.value
        state["spoken_consent_confirmed"] = session.screening_started_at is not None
        unavailable = set()
        rejected_progress_tools = state.get("rejected_progress_tools")
        if isinstance(rejected_progress_tools, list):
            unavailable.update(rejected_progress_tools)
        if state.get("answer_lookup_unavailable"):
            unavailable.add("check_answer")
        if (
            session.replying_to_follow_up
            or session.unheard_follow_up
            or conversation.caller_went_quiet
        ):
            unavailable.add("continue_answer")
        revisit_targets = session.revisit_targets
        if not revisit_targets:
            unavailable.add("revisit_question")
        if unavailable or revisit_targets:
            tools = ToolsSchema(
                [
                    _restrict_revisit(tool, revisit_targets)
                    for tool in tools.standard_tools
                    if tool.name not in unavailable
                ],
                tools.custom_tools,
            )
        decision = CallerTurnContext(
            messages=[
                *frame.context.get_messages(),
                {"role": "user", "content": json.dumps(state, ensure_ascii=False)},
            ],
            tools=tools,
            tool_choice="required",
        )
        decision.turn = session.turn
        decision.node = node
        question = session.question
        decision.question_position = question.position if question else None
        self.decision_context = frame.context = decision
        logger.info(
            "screening_guard_checked",
            extra={
                "attempt_id": str(session.attempt.id),
                "turn": session.turn,
                "node": node.value,
                "question_position": None if session.in_opening else decision.question_position,
            },
        )
        return True


@dataclass(frozen=True, slots=True)
class ApprovedAction:
    context: CallerTurnContext
    name: str
    arguments: Mapping[str, object]


class TurnSupervisor(FrameProcessor):
    """Approve a single current model action before its Flows handler can run."""

    def __init__(self, guard: SharedTurnGuard) -> None:
        # Model tool dispatch starts immediately after it broadcasts the proposal frame.
        super().__init__(name="supervisor", enable_direct_mode=True)
        self.guard = guard
        self._approved: ApprovedAction | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Authorize model proposals and send any re-inference through the shared guard."""
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, FunctionCallsStartedFrame):
            self._approve(frame.function_calls)
        elif (
            direction is FrameDirection.UPSTREAM
            and isinstance(frame, LLMContextFrame)
            and not await self.guard.prepare_context(frame)
        ):
            return
        await self.push_frame(frame, direction)

    def _current_context(self) -> CallerTurnContext | None:
        context, conversation = self.guard.decision_context, self.guard.conversation
        session = self.guard.session
        question = session.question
        if (
            context is not None
            and conversation is not None
            and context.turn == session.turn
            and context.node == conversation.flow.current_node
            and context.question_position == (question.position if question else None)
            and session.end_reason is None
        ):
            return context
        return None

    def _approve(self, calls: Sequence[FunctionCallFromLLM]) -> None:
        self._approved = None
        context = self._current_context()
        if context is None or not isinstance(context.tools, ToolsSchema):
            return
        offered = {tool.name for tool in context.tools.standard_tools}
        candidates = [
            call
            for call in calls
            if call.context is context
            and call.function_name in offered
            and self._action_allowed(call.function_name)
        ]
        selected = next(
            (call for name in ACTION_PRIORITY for call in candidates if call.function_name == name),
            next(iter(candidates), None),
        )
        if selected is not None:
            self._approved = ApprovedAction(
                context, selected.function_name, dict(selected.arguments)
            )
        logger.info(
            "screening_supervisor_routed",
            extra={
                "attempt_id": str(self.guard.session.attempt.id),
                "turn": context.turn,
                "node": context.node.value,
                "question_position": None
                if self.guard.session.in_opening
                else context.question_position,
                "action": selected.function_name if selected else None,
                "reason": None if selected else "no_current_action",
            },
        )

    def _action_allowed(self, name: str) -> bool:
        # A withdrawal already in flight still applies when the interview deadline arrives.
        return not self.guard.session.finishing_answer or name == "withdraw_consent"

    def consume(self, node: Node, name: str, arguments: Mapping[str, object]) -> bool:
        """Allow only the exact selected proposal to execute, once."""
        approval, context = self._approved, self._current_context()
        if (
            approval is None
            or context is None
            or approval.context is not context
            or context.node != node
            or approval.name != name
            or approval.arguments != arguments
            or not self._action_allowed(name)
        ):
            return False
        self._approved = None
        return True
