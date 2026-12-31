"""Elastic consumer pools and lease renewal, without Redis or PostgreSQL."""

import logging
import os
from contextlib import contextmanager
from threading import Lock
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from pydantic import SecretStr, ValidationError

from recruitment.common.services.database import SharedDatabase
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.services.worker import JobWorker, Lease
from recruitment.modules.document_processing.schemas.documents import PageTranscript
from recruitment.modules.phase2 import Phase2
from recruitment.modules.workflow.services.elastic_pool import ElasticPool, PoolSize

IDLE_SECONDS = 0.3
JOB_SECONDS = 0.02


def wait_for(condition, timeout=5.0, tick=None):
    deadline = monotonic() + timeout
    while not condition():
        assert monotonic() < deadline, "condition not met in time"
        if tick:
            tick()
        sleep(0.01)


class Backlog:
    """A queue of fake jobs that records how many ran at the same time."""

    def __init__(self, jobs):
        self.remaining, self.running, self.busiest = jobs, 0, 0
        self.lock = Lock()

    def step(self):
        with self.lock:
            if not self.remaining:
                return False
            self.remaining -= 1
            self.running += 1
            self.busiest = max(self.busiest, self.running)
        sleep(JOB_SECONDS)
        with self.lock:
            self.running -= 1
        return True

    @contextmanager
    def consumer(self, slot):
        yield self.step


def test_pool_scales_up_under_backlog_and_cools_down_to_its_minimum(caplog):
    caplog.set_level(logging.INFO)
    backlog = Backlog(60)
    pool = ElasticPool(
        "intake",
        PoolSize(1, 4),
        IDLE_SECONDS,
        backlog.consumer,
        lambda: backlog.remaining,
        poll_seconds=0.01,
    )
    try:
        wait_for(lambda: pool.threads == 4, tick=pool.scale)
        wait_for(lambda: backlog.remaining == 0)
        assert backlog.busiest == 4
        wait_for(lambda: pool.threads == 1, tick=pool.scale)
        for _ in range(int(IDLE_SECONDS / 0.01) * 2):
            pool.scale()
            sleep(0.01)
        assert pool.threads == 1
    finally:
        pool.stop()
    messages = [record.getMessage() for record in caplog.records]
    assert any(m.startswith("pool.scale_up queue=intake threads=4 ") for m in messages)
    assert "pool.cool_down queue=intake threads=1" in messages
    assert not any("threads=5" in m or "threads=0" in m for m in messages)


def test_pool_replaces_a_consumer_that_crashed():
    @contextmanager
    def broken(slot):
        def step():
            raise RuntimeError("bug")

        yield step

    pool = ElasticPool(
        "email_in", PoolSize(1, 2), IDLE_SECONDS, broken, lambda: 0, poll_seconds=0.01
    )
    try:
        pool.scale()
        wait_for(lambda: pool.threads == 0)
        pool.scale()
        assert pool.threads == 1
    finally:
        pool.stop()


def test_lease_renewal_survives_a_transient_database_error(monkeypatch):
    worker = JobWorker(None, None, None, None, None)
    worker.lease_seconds = 0.03
    renewals = []
    failures = [AppError("PHASE2_DATABASE_UNAVAILABLE", "The database is unavailable.", 503)]

    @contextmanager
    def owned(lease):
        if failures:
            raise failures.pop()
        yield SimpleNamespace(execute=lambda *args: renewals.append(args))

    monkeypatch.setattr(worker, "owned", owned)
    with worker.heartbeat(Lease(uuid4(), uuid4(), uuid4(), {}, 1, 3)):
        wait_for(lambda: len(renewals) >= 2)
    assert not failures


def test_model_lease_and_output_settings_reach_the_providers(monkeypatch):
    for key in [key for key in os.environ if key.startswith("RECRUITMENT_")]:
        monkeypatch.delenv(key)
    configured = Settings(
        _env_file=None,
        auth_database_url="postgresql+psycopg://fixture@127.0.0.1/frontdesk_voice_test",
        profile_model="profile-fixture",
        grader_model="grader-fixture",
        llm_output_tokens=1024,
        lease_seconds=90,
    )
    sarvam = Phase2.configured(configured, None, None).worker.matcher.sarvam
    requests = []

    def post(endpoint, body):
        requests.append(body)
        message = {"content": '{"text":"ok","readable":true}'}
        return {"choices": [{"finish_reason": "stop", "message": message}]}

    monkeypatch.setattr(sarvam, "post", post)
    sarvam.generate(PageTranscript, "Read.", [])
    sarvam.generate(PageTranscript, "Grade.", [], final=True, max_tokens=4096)
    assert [(body["model"], body["max_tokens"]) for body in requests] == [
        ("profile-fixture", 1024),
        ("grader-fixture", 4096),
    ]
    assert JobWorker(None, None, None, None, None, settings=configured).lease_seconds == 90


def test_worker_bounds_must_be_ordered():
    with pytest.raises(ValidationError, match="RECRUITMENT_WORKERS_INTAKE_MIN exceeds its MAX"):
        Settings(
            _env_file=None,
            auth_database_url="postgresql+psycopg://fixture@127.0.0.1/frontdesk_voice_test",
            workers_intake_min=5,
            workers_intake_max=2,
        )


def test_unexpected_job_failure_logs_its_traceback(monkeypatch, caplog):
    worker = JobWorker(None, None, None, None, None)
    failures = []

    @contextmanager
    def no_heartbeat(lease):
        yield

    def broken(lease):
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(worker, "heartbeat", no_heartbeat)
    monkeypatch.setattr(worker, "process", broken)
    monkeypatch.setattr(worker, "failed", lambda lease, error, observation: failures.append(error))
    with caplog.at_level(logging.ERROR):
        worker.execute(Lease(uuid4(), uuid4(), uuid4(), {}, 1, 3), None)
    (record,) = [item for item in caplog.records if "unexpected_job_failure" in item.message]
    assert record.exc_info and record.exc_info[0] is RuntimeError
    assert failures[0].code == "PHASE2_PROCESSING_FAILED"


def test_database_conflicts_are_logged_without_row_values(monkeypatch, caplog):
    class Conflict(psycopg.errors.UniqueViolation):
        sqlstate = "23505"

    database = SharedDatabase(
        SecretStr("postgresql://frontdesk_recruitment:fixture@127.0.0.1/frontdesk_phase2_test")
    )

    @contextmanager
    def connect(dsn):
        raise Conflict("Key (email)=(private@example.com) already exists.")
        yield

    monkeypatch.setattr(database, "connect", connect)
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(AppError, match="conflict"),
        database.transaction(),
    ):
        pass
    (record,) = caplog.records
    assert "sqlstate=23505" in record.message
    assert "private@example.com" not in record.message and not record.exc_info
