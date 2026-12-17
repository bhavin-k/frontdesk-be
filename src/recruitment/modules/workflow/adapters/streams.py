"""Dispatch pointers to durable Frontdesk jobs without copying candidate data into Redis."""

import os
from collections.abc import Callable
from typing import cast
from uuid import UUID, uuid4

from redis import Redis
from redis.exceptions import ResponseError

from recruitment.common.services.database import SharedDatabase

STREAMS = {
    "index_jd": "files",
    "match_cv": "files",
    "match_new_jd": "files",
    "align_transcript": "files",
    "send_email": "email",
    "process_email": "email",
    "screening_follow_up": "email",
    "booking_reminder": "email",
    "dial_attempt": "screening",
    "reconcile_call": "screening",
    "grade_screening": "screening",
}
GROUP = "frontdesk-workers"
REDIS_PREFIX = "frontdesk:jobs:"
RECLAIM_MS = 600_000
MAX_PER_RELAY = 50
QUEUE_TYPES = {
    queue: [job for job, target in STREAMS.items() if target == queue]
    for queue in ("files", "email", "screening")
}
PUBLISH = """
if redis.call('SET', KEYS[2], '1', 'NX', 'EX', 600) then
    return redis.call('XADD', KEYS[1], 'MAXLEN', '~', 10000, '*',
        'tenant', ARGV[1], 'job', ARGV[2])
end
return false
"""


class StreamDispatch:
    def __init__(self, database: SharedDatabase, url: str) -> None:
        self.database = database
        self.redis = Redis.from_url(url, decode_responses=True, socket_timeout=3, protocol=2)
        self.consumer = f"{os.getpid()}-{uuid4()}"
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
                    (QUEUE_TYPES[queue], queue == "screening", MAX_PER_RELAY),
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
        run(UUID(fields["tenant"]), UUID(fields["job"]))
        self.redis.xack(stream, GROUP, message_id)
        return True
