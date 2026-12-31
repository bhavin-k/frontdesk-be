"""Scheduler leadership, dead letters and exactly-once delivery on Redis and PostgreSQL."""

import os
from collections import Counter
from functools import partial
from threading import Lock
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from psycopg.types.json import Jsonb
from redis import Redis
from test_phase2_postgres import database as postgres_database
from test_phase2_postgres import tenant
from test_phase2_workers_unit import wait_for

from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.services.identity import ensure_member
from recruitment.modules.bulk_intake.services.worker import JobWorker
from recruitment.modules.workflow.adapters.streams import (
    DEAD_LETTER_SUFFIX,
    GROUP,
    REDIS_PREFIX,
    StreamDispatch,
    stream_consumer,
)
from recruitment.modules.workflow.services.elastic_pool import ElasticPool, PoolSize
from recruitment.modules.workflow.services.scheduler import LeaderLock, Scheduler

database = postgres_database
pytestmark = pytest.mark.integration


@pytest.fixture
def redis_url():
    url = os.environ.get("FRONTDESK_TEST_REDIS_URL")
    if not url:
        pytest.skip("Run `uv run python scripts/test_database.py start`.")
    # The disposable test Redis from scripts/test_database.py; streams must start empty.
    with Redis.from_url(url) as client:
        client.flushdb()
    return url


@pytest.fixture
def owner(database):
    identity = tenant()
    with database.transaction() as connection:
        ensure_member(connection, identity)
    yield identity
    # Leave nothing due behind so reruns on the same database relay only their own jobs.
    with database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.workflow_jobs SET status='cancelled',lease_token=NULL,
                      leased_until=NULL
               WHERE tenant_id=%s AND status IN ('queued','leased')""",
            (identity.tenant_id,),
        )


def add_jobs(database, owner, job_type, count):
    """Queue fake jobs dated a day back so the relay picks them before other tests' leftovers."""
    with database.transaction() as connection:
        return [
            connection.execute(
                """INSERT INTO frontdesk.workflow_jobs
                     (tenant_id,job_type,dedupe_key,payload,run_at)
                   VALUES (%s,%s,%s,%s,now()-interval '1 day') RETURNING id""",
                (owner.tenant_id, job_type, f"phase2:test:{uuid4()}", Jsonb({"action": "test"})),
            ).fetchone()["id"]
            for _ in range(count)
        ]


def statuses(database, jobs):
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT status FROM frontdesk.workflow_jobs WHERE id=ANY(%s)", (jobs,)
        ).fetchall()
    return Counter(row["status"] for row in rows)


class RecordingWorker(JobWorker):
    """Lease real jobs, record each run and skip other tests' tenants."""

    def __init__(self, database, tenant_id, seconds=0.0):
        super().__init__(database, None, None, None, None)
        self.tenant_id, self.seconds = tenant_id, seconds
        self.runs = Counter()
        self.started = {}
        self.lock = Lock()

    def run_once(self, tenant=None, job=None):
        return tenant == self.tenant_id and super().run_once(tenant, job)

    def process(self, lease):
        with self.lock:
            self.runs[lease.id] += 1
            self.started.setdefault(lease.id, monotonic())
        sleep(self.seconds)


class CountingDispatch:
    def __init__(self):
        self.published = 0

    def publish_due(self, *queues):
        self.published += 1


def test_one_scheduler_leads_and_another_takes_over_after_expiry(redis_url):
    key = f"frontdesk:test:leader:{uuid4()}"
    with Redis.from_url(redis_url, decode_responses=True) as client:
        first, second = CountingDispatch(), CountingDispatch()
        leader = Scheduler(None, first, LeaderLock(client, key, seconds=1), poll_mail=False)
        standby = Scheduler(None, second, LeaderLock(client, key, seconds=1), poll_mail=False)
        # Renewal keeps the lease past its one-second expiry while the leader keeps ticking.
        for _ in range(5):
            assert leader.tick()
            assert not standby.tick()
            sleep(0.4)
        assert (first.published, second.published) == (5, 0)
        sleep(1.2)
        assert standby.tick()
        assert not leader.tick()
        assert (first.published, second.published) == (5, 1)
        standby.lock.release()
        assert leader.tick()


def test_bad_entries_are_dead_lettered_and_outages_stay_pending(redis_url):
    dispatch = StreamDispatch(None, redis_url, consumer="test-consumer")
    stream = REDIS_PREFIX + "intake"
    tenant_id, good, broken, unavailable = uuid4(), uuid4(), uuid4(), uuid4()
    dispatch.redis.xgroup_create(stream, GROUP, id="0", mkstream=True)
    dispatch.redis.xadd(stream, {"tenant": "not-a-uuid", "job": str(good)})
    for job in (broken, good, unavailable):
        dispatch.redis.xadd(stream, {"tenant": str(tenant_id), "job": str(job)})
    ran = []

    def run(tenant, job):
        if job == broken:
            raise RuntimeError("bug")
        if job == unavailable:
            raise AppError("PHASE2_DATABASE_UNAVAILABLE", "The database is unavailable.", 503)
        ran.append(job)
        return True

    try:
        assert all(dispatch.consume("intake", run) for _ in range(3))
        with pytest.raises(AppError):
            dispatch.consume("intake", run)
        assert ran == [good]
        dead = dispatch.redis.xrange(stream + DEAD_LETTER_SUFFIX)
        assert [fields["reason"] for _, fields in dead] == ["MALFORMED_ENTRY", "RuntimeError"]
        assert dispatch.redis.xpending(stream, GROUP)["pending"] == 1
    finally:
        dispatch.redis.close()


def test_each_job_runs_exactly_once_across_threads(database, redis_url, owner):
    jobs = add_jobs(database, owner, "match_cv", 30)
    worker = RecordingWorker(database, owner.tenant_id, seconds=0.02)
    publisher = StreamDispatch(database, redis_url)
    stream = REDIS_PREFIX + "intake"
    # Every job is pointed to twice, as a stalled leader or a reclaimed entry would do.
    for job in jobs + jobs:
        publisher.redis.xadd(stream, {"tenant": str(owner.tenant_id), "job": str(job)})
    pool = ElasticPool(
        "intake",
        PoolSize(4, 4),
        60,
        partial(stream_consumer, database, redis_url, "intake", worker.run_once),
        lambda: 0,
        poll_seconds=0.01,
    )
    try:
        pool.scale()
        assert pool.threads == 4
        wait_for(lambda: publisher.backlog("intake") == 0, timeout=30)
    finally:
        pool.stop()
        publisher.redis.close()
    assert set(worker.runs) == set(jobs)
    assert set(worker.runs.values()) == {1}
    assert statuses(database, jobs) == {"succeeded": 30}


def test_jobs_left_in_legacy_streams_are_relayed_to_the_new_queues(database, redis_url, owner):
    [match] = add_jobs(database, owner, "match_cv", 1)
    [dial] = add_jobs(database, owner, "dial_attempt", 1)
    [mail] = add_jobs(database, owner, "send_email", 1)
    dispatch = StreamDispatch(database, redis_url)
    for legacy, job in (("files", match), ("screening", dial), ("email", mail)):
        dispatch.redis.xadd(
            REDIS_PREFIX + legacy, {"tenant": str(owner.tenant_id), "job": str(job)}
        )
    try:
        dispatch.publish_due()
        for queue, job in (("intake", match), ("dial", dial), ("email_out", mail)):
            pointers = [
                UUID(fields["job"]) for _, fields in dispatch.redis.xrange(REDIS_PREFIX + queue)
            ]
            assert job in pointers
        worker = RecordingWorker(database, owner.tenant_id)
        while dispatch.consume("intake", worker.run_once) and match not in worker.runs:
            pass
        assert worker.runs[match] == 1
    finally:
        dispatch.redis.close()
