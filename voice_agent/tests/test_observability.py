import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from langfuse import Langfuse, LangfuseOtelSpanAttributes
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from voice_agent.core.observability import annotate, observe, screening_session, workflow
from voice_agent.modules.screening.contracts import ProposedGrades, TranscriptTurn
from voice_agent.modules.screening.grading import propose_grades
from voice_agent.modules.screening.telemetry import call_output, export_call_metrics
from voice_agent.modules.screening.trace import CallTrace


@pytest.mark.asyncio
async def test_voice_exports_metering_and_links_live_and_grading_without_transcripts():
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-voice-telemetry-test",
        secret_key="sk-test",
        span_exporter=exporter,
        tracing_enabled=True,
    )
    canary = "fictional caller says a private sentence"
    tenant, screening, attempt = uuid4(), uuid4(), uuid4()
    session = screening_session(tenant, screening)
    trace = CallTrace(str(attempt))
    trace.add("untrusted_event", text=canary)
    trace.add("turn_first_audio", turn=2, latency_ms=200, text=canary)
    trace.add(
        "pipecat_metric",
        metric_type="LLMUsageMetricsData",
        metric={"model": "glm5.3", "value": {"prompt_tokens": 23, "completion_tokens": 10}},
    )

    class Grader:
        async def propose(self, model, prompt, data, *, reasoning=None):
            assert data == canary and reasoning == "high"
            return ProposedGrades(grades=[]), {
                "usage": {"input_tokens": 41, "output_tokens": 18},
                "provider_request_id": canary,
            }

    try:
        with workflow(
            client, "voice.live", flow="voice.screening", session=session, as_type="agent"
        ) as observation:
            export_call_metrics(observation, trace, trace.snapshot())
            annotate(observation, output={"outcome": "completed", "turns": 2})
            with observe("voice.carrier_status", as_type="retriever"):
                pass
        with workflow(client, "voice.grade_screening", flow="voice.screening", session=session):
            await propose_grades(
                Grader(),
                "glm5.3",
                "synthetic prompt",
                canary,
                provider_name="sarvam",
                reasoning="high",
            )
        client.flush()
        spans = {span.name: span for span in exporter.get_finished_spans()}
        live, grade = spans["voice.live"], spans["voice.grade_screening"]
        assert live.context.trace_id != grade.context.trace_id
        assert live.attributes[LangfuseOtelSpanAttributes.OBSERVATION_TYPE] == "agent"
        assert '"turns": 2' in live.attributes[LangfuseOtelSpanAttributes.OBSERVATION_OUTPUT]
        lookup = spans["voice.carrier_status"]
        assert lookup.attributes[LangfuseOtelSpanAttributes.OBSERVATION_TYPE] == "retriever"
        assert lookup.parent.span_id == live.context.span_id
        assert session in str(live.attributes) and session in str(grade.attributes)
        assert "first_audio_ms" in str(live.attributes)
        assert '"input": 23' in str(spans["voice.live.model_usage"].attributes)
        assert '"input": 41' in str(spans["voice.post_call_grader"].attributes)
        assert "high" in str(spans["voice.post_call_grader"].attributes)
        assert all(canary not in span.to_json() for span in spans.values())
        assert all("synthetic prompt" not in span.to_json() for span in spans.values())
        assert all(str(attempt) not in span.to_json() for span in spans.values())
    finally:
        client.shutdown()


def test_live_trace_shows_turns_decisions_and_tool_result():
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-voice-timeline-test",
        secret_key="sk-test",
        span_exporter=exporter,
        tracing_enabled=True,
    )
    trace = CallTrace(str(uuid4()))
    trace.add("screening_flow_node", node="question", previous_node="consent", turn=2)
    trace.add("screening_supervisor_routed", node="question", action="check_answer", turn=3)
    trace.add("screening_flow_tool_called", node="question", action="check_answer", turn=3)
    trace.add(
        "screening_flow_tool_result",
        node="question",
        action="check_answer",
        turn=3,
        accepted=True,
    )
    trace.add("untrusted_event", text="discard this")
    turns = [
        TranscriptTurn(
            sequence_no=sequence,
            speaker=speaker,
            spoken_at=datetime.now(UTC),
            turn_text=line,
        )
        for sequence, speaker, line in (
            (4, "agent", "How did you test the service?"),
            (5, "candidate", "I tested it against a local database."),
        )
    ]
    try:
        with workflow(
            client,
            "voice.live",
            flow="voice.screening",
            session=None,
            as_type="agent",
            input_fields={"pipeline": "pipecat_flows"},
        ) as observation:
            annotate(observation, input_fields={"pipeline": "pipecat_flows", "question_count": 1})
            with observe(
                "voice.tool.check_answer", as_type="tool", input_fields={"turn": 3}
            ) as tool:
                annotate(tool, output={"ok": True, "next_node": None})
            annotate(
                observation,
                output=call_output(
                    trace,
                    turns,
                    outcome="completed",
                    reason="completed",
                    transcript_status="captured",
                ),
            )
            export_call_metrics(observation, trace, trace.snapshot())
        client.flush()
        spans = {span.name: span for span in exporter.get_finished_spans()}
        live = spans["voice.live"]
        inputs = json.loads(live.attributes[LangfuseOtelSpanAttributes.OBSERVATION_INPUT])
        result = json.loads(live.attributes[LangfuseOtelSpanAttributes.OBSERVATION_OUTPUT])
        assert inputs["question_count"] == 1
        assert [item["sequence"] for item in result["turns"]] == [4, 5]
        assert result["turns"][1]["text"] == turns[1].turn_text
        assert result["decisions"][0]["previous_node"] == "consent"
        assert result["decisions"][1]["action"] == "check_answer"
        assert result["tool_calls"][1]["accepted"] is True
        assert spans["voice.tool.check_answer"].parent.span_id == live.context.span_id
        assert "discard this" not in live.to_json()
    finally:
        client.shutdown()
