"""Capture sanitized per-call logs and calculate estimates from measured usage."""

import logging
from collections import defaultdict
from datetime import UTC, datetime
from statistics import median
from typing import Any

MAX_EVENTS = 10_000
PRICE_DATE = "2026-12-04"
MILLION = 1_000_000
SARVAM_LLM_RATES = {
    "sarvam-105b": (10.0, 0.25, 25.0),
    "sarvam-105b-conversations": (10.0, 0.25, 25.0),
    "gemma4": (35.0, 10.0, 90.0),
    "glm5.3": (126.0, 20.0, 390.0),
}
SARVAM_TTS_RATES = {"bulbul:v4-flash": 2.0, "bulbul:v3": 3.0}
FIELDS = (
    "metric_type",
    "metric",
    "latency_ms",
    "stream_id",
    "played",
    "queued",
    "cached",
    "question_position",
    "current_position",
    "target_position",
    "resolved_count",
    "resolution",
    "reason",
    "reason_text",
    "outcome",
    "fatal",
    "error",
    "turn",
    "node",
    "action",
    "warning_count",
    "general_question_count",
    "requested_language",
    "active_language",
    "accepted",
    "next_node",
)
EVENTS = {
    "screening_guard_checked",
    "screening_supervisor_routed",
    "screening_flow_tool_called",
    "screening_flow_tool_result",
    "screening_call_ended",
    "pipecat_metric",
    "greeting_audio",
    "turn_first_audio",
    "goodbye_playback",
    "hangup_accepted",
    "hangup_unconfirmed",
    "voice_pipeline_error",
    "local_recording_failed",
    "screening_progress_recorded",
    "screening_progress_rejected",
    "screening_action_rejected",
    "screening_followup_asked",
    "screening_question_clarified",
    "screening_question_revisited",
    "screening_revisit_rejected",
    "screening_hint_declined",
    "screening_off_topic_warning",
    "screening_process_explained",
    "screening_general_question_answered",
    "screening_general_question_redirected",
    "screening_language_request",
    "fast_response_queued",
    "screening_reply_retry",
    "screening_reply_fallback",
    "plivo_stream_started",
}


def sarvam_llm_cost(model: str, usage: dict[str, int]) -> float | None:
    """Estimate Sarvam chat charges with cache applied only to input."""
    rates = SARVAM_LLM_RATES.get(model)
    if rates is None or "prompt_tokens" not in usage or "completion_tokens" not in usage:
        return None
    full, cached, output = rates
    prompt = usage["prompt_tokens"]
    hits = min(prompt, usage.get("cache_read_input_tokens", 0))
    return round(
        ((prompt - hits) * full + hits * cached + usage["completion_tokens"] * output) / MILLION, 8
    )


class CallTrace(logging.Handler):
    """Collect the existing numeric and lifecycle logger events for one attempt."""

    def __init__(self, attempt_id: str) -> None:
        super().__init__()
        self.attempt_id = attempt_id
        self.events: list[dict[str, Any]] = []
        self.discarded = 0

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if record.__dict__.get("attempt_id") != self.attempt_id or message not in EVENTS:
            return
        self.add(
            message,
            level=record.levelname,
            **{key: record.__dict__[key] for key in FIELDS if key in record.__dict__},
        )

    def add(self, event: str, **fields: object) -> None:
        """Record a lifecycle event even when it precedes installation of the log handler."""
        if len(self.events) == MAX_EVENTS:
            self.discarded += 1
            return
        self.events.append({"event": event, "at": datetime.now(UTC).isoformat(), **fields})

    def snapshot(self) -> dict[str, object]:
        """Summarize metering while retaining individual events for diagnostics."""
        usage: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        speech_seconds: dict[str, float] = defaultdict(float)
        characters: dict[str, int] = defaultdict(int)
        latencies: dict[str, list[float]] = defaultdict(list)
        for event in self.events:
            if "latency_ms" in event:
                latencies[event["event"]].append(event["latency_ms"])
            metric = event.get("metric", {})
            model = metric.get("model", "unknown")
            kind = event.get("metric_type")
            value = metric.get("value")
            if kind == "LLMUsageMetricsData":
                usage[model]["requests"] += 1
                for key in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "cache_read_input_tokens",
                    "reasoning_tokens",
                ):
                    usage[model][key] += int(value.get(key) or 0)
            elif kind == "STTUsageMetricsData":
                speech_seconds[model] += float(value["audio_seconds"])
            elif kind == "TTSUsageMetricsData":
                characters[model] += int(value)
            elif kind in (
                "TTFBMetricsData",
                "TTFAMetricsData",
                "TTFATMetricsData",
                "ProcessingMetricsData",
            ):
                numeric = metric.get(
                    {"TTFAMetricsData": "ttfa", "TTFATMetricsData": "ttfat"}.get(kind, "value")
                )
                if isinstance(numeric, (float, int)):
                    latencies[f"{model}/{kind}"].append(numeric * 1000)
        llm_costs = {model: sarvam_llm_cost(model, tokens) for model, tokens in usage.items()}
        tts_costs = {
            model: round(count * SARVAM_TTS_RATES[model] / 1_000, 8)
            for model, count in characters.items()
            if model in SARVAM_TTS_RATES
        }
        stt_cost = (
            sum(seconds for model, seconds in speech_seconds.items() if model.startswith("saaras:"))
            * 0.49
            / 60
        )
        return {
            "events": list(self.events),
            "discarded_events": self.discarded,
            "usage": {
                "llm": dict(usage),
                "stt_audio_seconds": {
                    model: round(seconds, 3) for model, seconds in speech_seconds.items()
                },
                "tts_characters": dict(characters),
            },
            "latency_ms": {
                name: {
                    "samples": len(values),
                    "min": round(min(values)),
                    "median": round(median(values)),
                    "max": round(max(values)),
                }
                for name, values in latencies.items()
            },
            "cost": {
                "basis": "Sarvam public pay-as-you-go estimate, excluding GST",
                "rate_date": PRICE_DATE,
                "currency": "INR",
                "stt": round(stt_cost, 8),
                "llm": llm_costs,
                "tts": tts_costs,
                "subtotal": round(
                    stt_cost
                    + sum(cost or 0 for cost in llm_costs.values())
                    + sum(tts_costs.values()),
                    8,
                ),
                "cartesia_estimated_credits": {
                    **{
                        model: count
                        for model, count in characters.items()
                        if model.startswith("sonic-")
                    },
                    **{
                        model: round(seconds * 3, 3)
                        for model, seconds in speech_seconds.items()
                        if model == "ink-2"
                    },
                },
                "openai_estimated_stt_usd": {
                    model: round(seconds * 0.017 / 60, 8)
                    for model, seconds in speech_seconds.items()
                    if model in {"gpt-live-transcribe", "gpt-realtime-whisper"}
                },
                "unpriced_llm": sorted(model for model, cost in llm_costs.items() if cost is None),
                "unpriced_tts": sorted(set(characters) - tts_costs.keys()),
            },
        }
