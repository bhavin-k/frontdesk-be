from uuid import uuid4

import pytest
from langfuse import Langfuse, LangfuseOtelSpanAttributes
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from recruitment.common.services.observability import current_trace_link, observe
from recruitment.common.services.sarvam import SarvamDocuments, text_part
from recruitment.modules.bulk_intake.services.job_tracing import trace_job
from recruitment.modules.cv_matching.adapters.embeddings import NATIVE_DIMENSIONS, SarvamEmbeddings
from recruitment.modules.document_processing.schemas.documents import PageTranscript


def test_phase2_trace_survives_queue_boundary_without_document_content(monkeypatch):
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-phase2-telemetry-test",
        secret_key="sk-test",
        span_exporter=exporter,
        tracing_enabled=True,
    )
    canary = "fictional-candidate@example.invalid"
    sarvam = SarvamDocuments(None, 10)

    def provider_response(endpoint, body):
        if endpoint == "embeddings":
            assert canary in body["input"]
            return {
                "data": [{"index": 0, "embedding": [1.0] * NATIVE_DIMENSIONS}],
                "usage": {"prompt_tokens": 15},
            }
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": PageTranscript(text=canary, readable=True).model_dump_json()
                    },
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 7},
        }

    monkeypatch.setattr(sarvam, "post", provider_response)
    tenant, file = uuid4(), uuid4()
    try:
        with trace_job(
            client,
            uuid4(),
            tenant,
            {"action": "parse", "file": str(file)},
            attempts=1,
            queue_delay_ms=9,
        ):
            result = sarvam.generate(PageTranscript, canary, [text_part(canary)])
            assert result.text == canary
            SarvamEmbeddings(sarvam).embed_document(canary)
            link = current_trace_link()
        assert link is not None
        assert current_trace_link() is None
        with (
            trace_job(
                client,
                uuid4(),
                tenant,
                {"action": "grade", "langfuse": link},
                attempts=2,
                queue_delay_ms=21,
            ),
            pytest.raises(ValueError, match=canary),
            observe("phase2.synthetic_failure"),
        ):
            raise ValueError(canary)
        client.flush()
        spans = {span.name: span for span in exporter.get_finished_spans()}
        assert spans["phase2.parse"].context.trace_id == spans["phase2.grade"].context.trace_id
        assert spans["phase2.grade"].parent.span_id == spans["phase2.parse"].context.span_id
        assert (
            spans["phase2.PageTranscript"].parent.span_id == spans["phase2.parse"].context.span_id
        )
        assert "glm5.3-flash" in str(spans["phase2.PageTranscript"].attributes)
        assert '"input": 12' in str(spans["phase2.PageTranscript"].attributes)
        embedding = spans["phase2.embedding"]
        assert embedding.attributes[LangfuseOtelSpanAttributes.OBSERVATION_TYPE] == "embedding"
        assert '"input": 15' in str(embedding.attributes)
        assert (
            '"stored_dimensions": 1536'
            in embedding.attributes[LangfuseOtelSpanAttributes.OBSERVATION_OUTPUT]
        )
        assert "ValueError" in str(spans["phase2.synthetic_failure"].attributes)
        assert all(canary not in span.to_json() for span in spans.values())
        assert all(str(tenant) not in span.to_json() for span in spans.values())
    finally:
        client.shutdown()


def test_phase2_telemetry_failure_does_not_change_workflow(monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("SDK unavailable")

    monkeypatch.setattr(Langfuse, "start_as_current_observation", unavailable)
    client = Langfuse(
        public_key="pk-disabled-export-test",
        secret_key="sk-test",
        span_exporter=InMemorySpanExporter(),
        tracing_enabled=True,
    )
    try:
        with trace_job(
            client, uuid4(), uuid4(), {"action": "parse"}, attempts=1, queue_delay_ms=0
        ) as observation:
            assert observation is None
            assert current_trace_link() is None
            with observe("phase2.nested") as nested:
                assert nested is None
    finally:
        client.shutdown()
