"""Dispatch pointers to durable Frontdesk jobs without copying candidate data into Redis."""

import logging
import os
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import cast
from uuid import UUID, uuid4

from redis import Redis
from redis.exceptions import RedisError, ResponseError
from redis.typing import EncodableT, FieldT

from recruitment.common.services.database import SharedDatabase
from recruitment.core.errors import AppError

logger = logging.getLogger(__name__)
STREAMS = {
    "index_jd": "intake",
    "match_cv": "intake",
    "match_new_jd": "intake",
    "align_transcript": "transcript",
    "process_email": "email_in",
    "send_email": "email_out",
    "screening_follow_up": "email_out",
    "booking_reminder": "email_out",
    "dial_attempt": "dial",
    "reconcile_call": "dial",
    "grade_screening": "grade",
}
# The voice agent consumes these and owns every job in them, not only Phase 2 jobs.
VOICE_QUEUES = frozenset({"dial", "grade"})
GROUP = "frontdesk-workers"
REDIS_PREFIX = "frontdesk:jobs:"
DEAD_LETTER_SUFFIX = ":dead"
DEAD_LETTER_MAXLEN = 10_000
RECLAIM_MS = 600_000
MAX_PER_RELAY = 50
QUEUE_TYPES = {
    queue: [job for job, target in STREAMS.items() if target == queue]
    for queue in dict.fromkeys(STREAMS.values())
}
PUBLISH = """
if redis.call('SET', KEYS[2], '1', 'NX', 'EX', 600) then
    return redis.call('XADD', KEYS[1], 'MAXLEN', '~', 10000, '*',
        'tenant', ARGV[1], 'job', ARGV[2])
end
return false
"""


class StreamDispatch:
    def __init__(self, database: SharedDatabase, url: str, consumer: str | None = None) -> None:
        self.database = database
        self.redis = Redis.from_url(url, decode_responses=True, socket_timeout=3, protocol=2)
        self.consumer = consumer or f"{os.getpid()}-{uuid4()}"
        self.groups: set[str] = set()

    def publish_due(self, *queues: str) -> None:
        with self.database.transaction() as connection:
            rows = [
                row
                for queue in queues or QUEUE_TYPES
                for row in connection.execute(
                    """SELECT tenant_id,id,job_type,attempt_count,run_at
                       FROM frontdesk.workflow_jobs
                       WHERE job_type=ANY(%s) AND (%s OR dedupe_key LIKE 'phase2:%%')
                         AND ((status='queued' AND run_at<=now())
                           OR (status='leased' AND leased_until<=now()))
                       ORDER BY run_at,id LIMIT %s""",
                    (QUEUE_TYPES[queue], queue in VOICE_QUEUES, MAX_PER_RELAY),
                ).fetchall()
            ]
        for row in rows:
            stream = REDIS_PREFIX + STREAMS[row["job_type"]]
            generation = f"{row['id']}:{row['attempt_count']}:{row['run_at'].isoformat()}"
            self.redis.eval(
                PUBLISH,
                2,
                stream,
                stream + ":sent:" + generation,
                str(row["tenant_id"]),
                str(row["id"]),
            )

    def backlog(self, queue: str) -> int:
        """Count entries waiting for delivery plus those delivered but not yet acknowledged."""
        stream = REDIS_PREFIX + queue
        try:
            groups = self.redis.xinfo_groups(stream)
        except ResponseError:
            return 0
        for group in groups:
            if group["name"] == GROUP:
                lag = group.get("lag")
                if lag is None:
                    # Redis cannot compute the lag after trimming; count past the last delivery.
                    after = "(" + group["last-delivered-id"]
                    lag = len(self.redis.xrange(stream, min=after, count=MAX_PER_RELAY) or [])
                return int(lag) + int(group["pending"])
        # No consumer has joined yet, so every entry is still waiting.
        return int(self.redis.xlen(stream))

    def consume(self, queue: str, run: Callable[[UUID, UUID], bool]) -> bool:
        stream = REDIS_PREFIX + queue
        if stream not in self.groups:
            try:
                self.redis.xgroup_create(stream, GROUP, id="0", mkstream=True)
            except ResponseError as error:
                if not str(error).startswith("BUSYGROUP"):
                    raise
            self.groups.add(stream)
        try:
            pending = self.redis.xautoclaim(stream, GROUP, self.consumer, RECLAIM_MS, count=1)[1]
            if not pending:
                results = cast(
                    list[tuple[str, list[tuple[str, dict[str, str]]]]],
                    self.redis.xreadgroup(GROUP, self.consumer, {stream: ">"}, count=1),
                )
                pending = results[0][1] if results else []
        except ResponseError as error:
            if not str(error).startswith("NOGROUP"):
                raise
            self.groups.discard(stream)
            return False
        if not pending:
            return False
        message_id, fields = pending[0]
        try:
            tenant, job = UUID(fields["tenant"]), UUID(fields["job"])
        except (KeyError, TypeError, ValueError):
            # A trimmed entry is reclaimed without fields; it has nothing left to run.
            self.dead_letter(stream, message_id, fields or {}, "MALFORMED_ENTRY")
            return True
        try:
            run(tenant, job)
        except (AppError, RedisError):
            # The database or Redis is down; leave the entry pending so it is reclaimed later.
            raise
        except Exception as error:
            self.dead_letter(stream, message_id, fields, type(error).__name__)
            return True
        self.redis.xack(stream, GROUP, message_id)
        return True

    def dead_letter(self, stream: str, entry: str, fields: dict[str, str], reason: str) -> None:
        """Park an entry that cannot be run so one bad job never stops its consumer."""
        logger.error("stream.dead_letter stream=%s entry=%s reason=%s", stream, entry, reason)
        body: dict[FieldT, EncodableT] = {key: value for key, value in fields.items()}
        body.update(entry=entry, reason=reason)
        self.redis.xadd(
            stream + DEAD_LETTER_SUFFIX, body, maxlen=DEAD_LETTER_MAXLEN, approximate=True
        )
        self.redis.xack(stream, GROUP, entry)


@contextmanager
def stream_consumer(
    database: SharedDatabase, url: str, queue: str, run: Callable[[UUID, UUID], bool], slot: int
) -> Iterator[Callable[[], bool]]:
    """Give each pool thread its own Redis connection and a stable consumer name."""
    name = f"{socket.gethostname()}-{os.getpid()}-{queue}-{slot}"
    dispatch = StreamDispatch(database, url, consumer=name)
    try:
        yield partial(dispatch.consume, queue, run)
    finally:
        dispatch.redis.close()
