"""Workers simulation: a burst of mixed jobs through the scheduler and elastic pools."""

import logging
from collections import Counter
from functools import partial
from threading import Event, Lock, Thread
from time import monotonic

import pytest
from redis import Redis
from test_phase2_postgres import database as postgres_database
from test_phase2_workers_postgres import RecordingWorker, add_jobs, statuses
from test_phase2_workers_postgres import owner as owner_fixture
from test_phase2_workers_postgres import redis_url as redis_fixture
from test_phase2_workers_unit import wait_for

from recruitment.modules.workflow.adapters.streams import StreamDispatch, stream_consumer
from recruitment.modules.workflow.services.elastic_pool import ElasticPool, PoolSize
from recruitment.modules.workflow.services.scheduler import LeaderLock, Scheduler

database, owner, redis_url = postgres_database, owner_fixture, redis_fixture
pytestmark = pytest.mark.integration
TICK_SECONDS = 0.2
IDLE_SECONDS = 1.0
INTAKE_SECONDS = 0.3
DIAL_START_LIMIT_SECONDS = 5
BOUNDS = {
    "intake": (1, 4),
    "email_in": (1, 3),
    "email_out": (1, 3),
    "grade": (1, 3),
    "dial": (1, 5),
}


class VoiceStandIn:
    """Record dial and grade jobs the way the voice agent would pick them up."""

    def __init__(self, database, tenant_id):
        self.database, self.tenant_id = database, tenant_id
        self.runs, self.started = Counter(), {}
        self.lock = Lock()

    def run(self, tenant, job):
        if tenant != self.tenant_id:
            return False
        with self.database.transaction() as connection:
            claimed = connection.execute(
                """UPDATE frontdesk.workflow_jobs SET status='succeeded',completed_at=now()
                   WHERE tenant_id=%s AND id=%s AND status='queued' RETURNING id""",
                (tenant, job),
            ).fetchone()
        if claimed:
            with self.lock:
                self.runs[job] += 1
                self.started.setdefault(job, monotonic())
        return bool(claimed)


def test_burst_scales_pools_keeps_dialing_prompt_and_cools_down(
    database, redis_url, owner, caplog, request
):
    caplog.set_level(logging.INFO)
    worker = RecordingWorker(database, owner.tenant_id, seconds=0.1)
    slow = RecordingWorker(database, owner.tenant_id, seconds=INTAKE_SECONDS)
    voice = VoiceStandIn(database, owner.tenant_id)
    runs = {"intake": slow.run_once, "email_in": worker.run_once, "email_out": worker.run_once}
    runs |= {"grade": voice.run, "dial": voice.run}
    monitor = StreamDispatch(database, redis_url)
    leader = Redis.from_url(redis_url, decode_responses=True)
    scheduler = Scheduler(database, monitor, LeaderLock(leader), poll_mail=False)
    pools = {
        queue: ElasticPool(
            queue,
            PoolSize(*BOUNDS[queue]),
            IDLE_SECONDS,
            partial(stream_consumer, database, redis_url, queue, run),
            partial(monitor.backlog, queue),
            poll_seconds=0.05,
        )
        for queue, run in runs.items()
    }
    busiest = Counter()
    stop = Event()

    def supervise():
        while not stop.is_set():
            scheduler.tick()
            for queue, pool in pools.items():
                pool.scale()
                busiest[queue] = max(busiest[queue], pool.threads)
            stop.wait(TICK_SECONDS)

    supervisor = Thread(target=supervise, daemon=True)
    outcome = "FAIL"
    try:
        intake = add_jobs(database, owner, "match_cv", 30)
        mail = add_jobs(database, owner, "process_email", 10) + add_jobs(
            database, owner, "send_email", 10
        )
        grades = add_jobs(database, owner, "grade_screening", 5)
        supervisor.start()
        wait_for(lambda: pools["intake"].threads == 4, timeout=10)
        enqueued = monotonic()
        dials = add_jobs(database, owner, "dial_attempt", 5)
        wait_for(lambda: len(voice.started) == 10, timeout=30)
        assert set(voice.started) == set(dials + grades)
        assert len(slow.runs) < len(intake), "intake must still be saturated while dialing"
        assert all(voice.started[job] - enqueued < DIAL_START_LIMIT_SECONDS for job in dials)
        wait_for(lambda: len(slow.runs) == 30 and len(worker.runs) == 20, timeout=60)
        assert set(slow.runs.values()) == set(worker.runs.values()) == {1}
        assert set(voice.runs.values()) == {1}
        everything = intake + mail + grades + dials
        wait_for(lambda: statuses(database, everything) == {"succeeded": 60}, timeout=10)
        assert busiest["intake"] == 4
        wait_for(lambda: all(pool.threads == 1 for pool in pools.values()), timeout=20)

        def messages():
            return [record.getMessage() for record in caplog.records]

        # A retiring thread logs just after it leaves the pool.
        wait_for(lambda: "pool.cool_down queue=intake threads=1" in messages(), timeout=5)
        assert any(m.startswith("pool.scale_up queue=intake threads=4 ") for m in messages())
        outcome = "PASS"
    finally:
        stop.set()
        supervisor.join(timeout=5)
        for pool in pools.values():
            pool.stop()
        scheduler.lock.release()
        leader.close()
        monitor.redis.close()
        reporter = request.config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_line("")
        reporter.write_line(
            f"{'Workers sim: 60 mixed jobs, scale up, prompt dials, cool down':<62} {outcome}"
            f"  peak threads {dict(busiest)}"
        )
