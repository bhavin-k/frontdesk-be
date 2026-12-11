"""Send explicitly selected telemetry fields to Langfuse."""

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from typing import Literal, cast
from urllib.parse import urlsplit

from langfuse import (
    Langfuse,
    LangfuseEmbedding,
    LangfuseGeneration,
    LangfuseGuardrail,
    LangfuseRetriever,
    LangfuseSpan,
    propagate_attributes,
)
from langfuse.span_filter import is_langfuse_span
from langfuse.types import SpanLevel, TraceContext
from pydantic import SecretStr

logger = logging.getLogger(__name__)
_client: ContextVar[Langfuse | None] = ContextVar("langfuse_client", default=None)
_link: ContextVar[dict[str, str] | None] = ContextVar("langfuse_link", default=None)
type Observation = (
    LangfuseSpan | LangfuseGeneration | LangfuseEmbedding | LangfuseGuardrail | LangfuseRetriever
)
type ObservationKind = Literal["span", "guardrail", "retriever", "embedding"]
type TraceValue = str | int | float | bool | None | Sequence[TraceValue] | TraceFields
type TraceFields = Mapping[str, TraceValue]


def connect(
    public_key: SecretStr | None, secret_key: SecretStr | None, base_url: str, environment: str
) -> Langfuse | None:
    if public_key is None and secret_key is None:
        return None
    if not public_key or not secret_key:
        logger.warning("langfuse_configuration_incomplete")
        return None
    try:
        origin = urlsplit(base_url)
        if not all(
            (
                public_key and public_key.get_secret_value().strip(),
                secret_key and secret_key.get_secret_value().strip(),
                origin.scheme in {"http", "https"},
                origin.hostname,
                not (origin.username or origin.password or origin.query or origin.fragment),
            )
        ):
            logger.warning("langfuse_configuration_incomplete")
            return None
        return Langfuse(
            public_key=public_key.get_secret_value(),
            secret_key=secret_key.get_secret_value(),
            base_url=base_url.rstrip("/"),
            environment=environment,
            timeout=3,
            should_export_span=is_langfuse_span,
        )
    except Exception:
        logger.warning("langfuse_initialization_failed")
        return None


def shutdown(client: Langfuse | None) -> None:
    if client is not None:
        try:
            client.shutdown()
        except Exception:
            logger.warning("langfuse_shutdown_failed")


def annotate(
    observation: Observation | None,
    *,
    level: SpanLevel | None = None,
    status: str | None = None,
    usage: dict[str, int] | None = None,
    output: TraceFields | None = None,
    **metadata: object,
) -> None:
    if observation is not None:
        try:
            observation.update(
                metadata=metadata or None,
                level=level,
                status_message=status,
                usage_details=usage or None,
                output=output,
            )
        except Exception:
            logger.warning("langfuse_observation_update_failed")


def token_usage(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    usage = {}
    for target, keys in (
        ("input", ("input_tokens", "prompt_tokens")),
        ("output", ("output_tokens", "completion_tokens")),
        ("total", ("total_tokens",)),
    ):
        for key in keys:
            count = value.get(key)
            if type(count) is int and count >= 0:
                usage[target] = count
                break
    return usage


def current_trace_link() -> dict[str, str] | None:
    return _link.get()


@contextmanager
def observe(
    name: str,
    *,
    model: str | None = None,
    as_type: ObservationKind | None = None,
    input_fields: TraceFields | None = None,
    **metadata: object,
) -> Iterator[Observation | None]:
    with _observation(
        _client.get(),
        name,
        model=model,
        as_type=as_type,
        input_fields=input_fields,
        metadata=metadata,
    ) as observation:
        yield observation


@contextmanager
def workflow(
    client: Langfuse | None,
    name: str,
    *,
    flow: str,
    session: str | None,
    trace_context: TraceContext | None = None,
    input_fields: TraceFields | None = None,
    **metadata: object,
) -> Iterator[Observation | None]:
    token = _client.set(client)
    try:
        with _observation(
            client,
            name,
            flow=flow,
            session=session,
            trace_context=trace_context,
            input_fields=input_fields,
            metadata=metadata,
        ) as observation:
            link = None
            if observation is not None and session is not None:
                link = {
                    "trace_id": observation.trace_id,
                    "parent_span_id": observation.id,
                    "session": session,
                }
            link_token = _link.set(link)
            try:
                yield observation
            finally:
                _link.reset(link_token)
    finally:
        _client.reset(token)


@contextmanager
def _observation(
    client: Langfuse | None,
    name: str,
    *,
    model: str | None = None,
    as_type: ObservationKind | None = None,
    input_fields: TraceFields | None = None,
    flow: str | None = None,
    session: str | None = None,
    trace_context: TraceContext | None = None,
    metadata: dict[str, object],
) -> Iterator[Observation | None]:
    if client is None:
        yield None
        return
    contexts = ExitStack()
    observation: Observation | None = None
    try:
        if as_type == "embedding":
            observation = contexts.enter_context(
                client.start_as_current_observation(
                    name=name,
                    as_type="embedding",
                    model=model,
                    input=input_fields,
                    metadata=metadata,
                )
            )
        elif model is not None:
            observation = contexts.enter_context(
                client.start_as_current_observation(
                    name=name,
                    as_type="generation",
                    model=model,
                    input=input_fields,
                    metadata=metadata,
                )
            )
        else:
            observation = cast(
                Observation,
                contexts.enter_context(
                    client.start_as_current_observation(
                        name=name,
                        as_type=as_type or "span",
                        trace_context=trace_context,
                        input=input_fields,
                        metadata=metadata,
                    )
                ),
            )
        if flow:
            contexts.enter_context(
                propagate_attributes(session_id=session, trace_name=flow, tags=[flow])
            )
    except Exception:
        logger.warning("langfuse_observation_start_failed")
    try:
        yield observation
    except BaseException as exc:
        # The SDK never sees an application exception or its potentially sensitive message.
        error_type = type(exc).__name__
        annotate(observation, level="ERROR", status=error_type, output={"error_type": error_type})
        raise
    finally:
        try:
            contexts.close()
        except Exception:
            logger.warning("langfuse_observation_end_failed")
