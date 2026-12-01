"""Per-request database query counting for Server-Timing and slow-request warnings.

The middleware stores a mutable record in a ContextVar before the route runs. Sync
routes run in a worker thread that inherits a copy of the context, so they share
the same record object and the counts are visible to the middleware afterwards.
"""

from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any

from sqlalchemy import Engine, event

QUERY_WARNING_THRESHOLD = 15


@dataclass
class RequestMetrics:
    queries: int = 0
    transactions: int = 0
    db_seconds: float = 0.0
    _started: list[float] = field(default_factory=list)


current: ContextVar[RequestMetrics | None] = ContextVar("request_metrics", default=None)


def instrument(engine: Engine) -> None:
    @event.listens_for(engine, "before_cursor_execute")
    def before(*_: Any) -> None:
        metrics = current.get()
        if metrics is not None:
            metrics._started.append(perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def after(*_: Any) -> None:
        metrics = current.get()
        if metrics is not None and metrics._started:
            metrics.queries += 1
            metrics.db_seconds += perf_counter() - metrics._started.pop()

    @event.listens_for(engine, "begin")
    def begin(*_: Any) -> None:
        metrics = current.get()
        if metrics is not None:
            metrics.transactions += 1
