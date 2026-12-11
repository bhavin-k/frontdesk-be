import re
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from hashlib import blake2s
from uuid import UUID

from langfuse import Langfuse
from langfuse.types import TraceContext

from recruitment.common.models.database import Row
from recruitment.common.services.observability import Observation, TraceFields, workflow

ACTIONS = {
    "parse",
    "purge_document",
    "publish",
    "index_cv",
    "reindex_cv",
    "reindex_jd",
    "retrieve_cv",
    "retrieve_jd",
    "grade",
}
TRACE_ID = re.compile(r"[0-9a-f]{32}")
SPAN_ID = re.compile(r"[0-9a-f]{16}")


def correlation(tenant: UUID, identifier: UUID) -> str:
    return blake2s(tenant.bytes + identifier.bytes, digest_size=16).hexdigest()


def trace_recruiter_action(
    client: Langfuse | None,
    name: str,
    tenant: UUID,
    reference: UUID,
    *,
    input_fields: TraceFields | None = None,
) -> AbstractContextManager[Observation | None]:
    return workflow(
        client,
        name,
        flow="phase2.workflow",
        session=correlation(tenant, reference),
        input_fields=input_fields,
    )


def trace_context(job_id: UUID, tenant: UUID, payload: Row) -> tuple[TraceContext, str]:
    link = payload.get("langfuse")
    if isinstance(link, dict):
        trace, parent, session = (link.get(k) for k in ("trace_id", "parent_span_id", "session"))
        if (
            isinstance(trace, str)
            and TRACE_ID.fullmatch(trace)
            and isinstance(parent, str)
            and SPAN_ID.fullmatch(parent)
            and isinstance(session, str)
            and TRACE_ID.fullmatch(session)
        ):
            return {"trace_id": trace, "parent_span_id": parent}, session
    reference = payload.get("file") or payload.get("revision") or payload.get("cv")
    try:
        identifier = UUID(reference) if isinstance(reference, str) else job_id
    except ValueError:
        identifier = job_id
    return {"trace_id": correlation(tenant, job_id)}, correlation(tenant, identifier)


@contextmanager
def trace_job(
    client: Langfuse | None,
    job_id: UUID,
    tenant: UUID,
    payload: Row,
    *,
    attempts: int,
    queue_delay_ms: int | None,
) -> Iterator[Observation | None]:
    if client is None:
        yield None
        return
    context, session = trace_context(job_id, tenant, payload)
    action = payload.get("action")
    stage = action if isinstance(action, str) and action in ACTIONS else "unknown"
    references = {}
    for field in ("file", "revision", "cv", "jd"):
        if isinstance(value := payload.get(field), str):
            try:
                references[field] = str(UUID(value))
            except ValueError:
                continue
    with workflow(
        client,
        f"phase2.{stage}",
        flow="phase2.workflow",
        session=session,
        trace_context=context,
        input_fields={"action": stage, "attempt": attempts, "references": references},
        attempt=attempts,
        queue_delay_ms=queue_delay_ms,
    ) as observation:
        yield observation
