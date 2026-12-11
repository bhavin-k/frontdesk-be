"""Format the saved call timeline and measured usage for observability."""

from voice_agent.core.observability import (
    Observation,
    TraceFields,
    TraceValue,
    annotate,
    observe,
    token_usage,
)
from voice_agent.modules.screening.contracts import TranscriptTurn
from voice_agent.modules.screening.trace import CallTrace

MAX_TURN_TIMINGS = 120
MAX_TRANSCRIPT_TURNS = 200
MAX_UTTERANCE_CHARACTERS = 2_000
MAX_DECISION_EVENTS = 400
DECISION_EVENTS = {
    "screening_flow_node",
    "screening_guard_checked",
    "screening_supervisor_routed",
    "screening_progress_recorded",
    "screening_progress_rejected",
    "screening_action_rejected",
}
TOOL_EVENTS = {"screening_flow_tool_called", "screening_flow_tool_result"}
EVENT_FIELDS = (
    "event",
    "at",
    "turn",
    "node",
    "previous_node",
    "next_node",
    "action",
    "question_position",
    "resolution",
    "accepted",
)


def call_output(
    trace: CallTrace,
    turns: list[TranscriptTurn],
    *,
    outcome: str,
    reason: str,
    transcript_status: str,
) -> TraceFields:
    decisions: list[TraceFields] = []
    tool_calls: list[TraceFields] = []
    for event in trace.events:
        if event["event"] in DECISION_EVENTS:
            timeline = decisions
        elif event["event"] in TOOL_EVENTS:
            timeline = tool_calls
        else:
            continue
        details: dict[str, TraceValue] = {
            key: event[key]
            for key in EVENT_FIELDS
            if key in event and type(event[key]) in {str, int, bool}
        }
        if (
            event["event"] == "screening_supervisor_routed"
            and event.get("reason") == "no_current_action"
        ):
            details["reason"] = "no_current_action"
        timeline.append(details)
    return {
        "outcome": outcome,
        "reason": reason,
        "transcript_status": transcript_status,
        "turns": [
            {
                "sequence": turn.sequence_no,
                "speaker": turn.speaker,
                "text": turn.turn_text[:MAX_UTTERANCE_CHARACTERS],
                "at": turn.spoken_at.isoformat(),
                "interrupted": turn.interrupted,
                "text_truncated": len(turn.turn_text) > MAX_UTTERANCE_CHARACTERS,
            }
            for turn in turns[:MAX_TRANSCRIPT_TURNS]
        ],
        "transcript_truncated": len(turns) > MAX_TRANSCRIPT_TURNS,
        "decisions": decisions[:MAX_DECISION_EVENTS],
        "tool_calls": tool_calls[:MAX_DECISION_EVENTS],
        "omitted_decisions": max(0, len(decisions) - MAX_DECISION_EVENTS),
        "omitted_tool_events": max(0, len(tool_calls) - MAX_DECISION_EVENTS),
    }


def export_call_metrics(
    observation: Observation | None, trace: CallTrace, snapshot: dict[str, object]
) -> None:
    if observation is None:
        return
    usage = snapshot["usage"]
    if not isinstance(usage, dict):
        return
    turn_timings = [
        {"turn": event.get("turn"), "first_audio_ms": event["latency_ms"]}
        for event in trace.events
        if event["event"] == "turn_first_audio" and type(event.get("latency_ms")) is int
    ]
    annotate(
        observation,
        latency_ms=snapshot["latency_ms"],
        stt_audio_seconds=usage["stt_audio_seconds"],
        tts_characters=usage["tts_characters"],
        call_cost_estimates=snapshot["cost"],
        turn_first_audio=turn_timings[:MAX_TURN_TIMINGS],
        omitted_turn_timings=max(0, len(turn_timings) - MAX_TURN_TIMINGS),
        discarded_local_events=trace.discarded,
    )
    for model, tokens in usage["llm"].items():
        with observe("voice.live.model_usage", model=model, aggregated=True) as generation:
            annotate(generation, usage=token_usage(tokens), request_count=tokens["requests"])
