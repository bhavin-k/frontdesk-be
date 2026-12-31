"""Dial and grade pools: scaling, dead letters and the carrier channel limit."""

import asyncio
import logging
from contextlib import asynccontextmanager
from time import monotonic
from typing import Any
from uuid import uuid4

import pytest
from ats_calls import accepted, ats_booking, live_settings, run
from conftest import TEST_DATABASE_STATE, SharedDatabase, load_test_environment
from psycopg import OperationalError
from pydantic import SecretStr

from voice_agent.adapters.jobs import DIAL_JOBS, Jobs
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.streams import DEAD_LETTER_SUFFIX, DIAL_STREAM, GROUP, ScreeningDispatch
from voice_agent.main import stream_pools
from voice_agent.modules.screening.call_service import LinesBusy
from voice_agent.modules.screening.pool import StreamPool
from voice_agent.modules.screening.worker import Worker

IDLE_SECONDS = 0.3


async def wait_for(condition: Any, timeout: float = 5.0, tick: Any = None) -> None:
    deadline = monotonic() + timeout
    while not condition():
        assert monotonic() < deadline, "condition not met in time"
        if tick:
            await tick()
        await asyncio.sleep(0.01)


def test_pool_scales_up_under_backlog_and_cools_down(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)

    async def exercise() -> None:
        state = {"remaining": 40, "running": 0, "busiest": 0}

        async def step() -> bool:
            if not state["remaining"]:
                return False
            state["remaining"] -= 1
            state["running"] += 1
            state["busiest"] = max(state["busiest"], state["running"])
            await asyncio.sleep(0.02)
            state["running"] -= 1
            return True

        @asynccontextmanager
        async def consumer(slot: int) -> Any:
            yield step

        async def backlog() -> int:
            return state["remaining"]

        pool = StreamPool("grade", 1, 3, IDLE_SECONDS, consumer, backlog)
        await wait_for(lambda: len(pool.tasks) == 3, tick=pool.scale)
        await wait_for(lambda: state["remaining"] == 0)
        assert state["busiest"] == 3
        await wait_for(lambda: len(pool.tasks) == 1, tick=pool.scale)
        for task in pool.tasks.values():
            task.cancel()

    run(exercise())
    messages = [record.getMessage() for record in caplog.records]
    assert any(m.startswith("pool.scale_up queue=grade threads=3 ") for m in messages)
    assert "pool.cool_down queue=grade threads=1" in messages


@pytest.mark.integration
def test_step_dead_letters_bad_entries_and_leaves_outages_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not TEST_DATABASE_STATE.exists():
        pytest.skip("Run `uv run python scripts/test_database.py start`.")
    url = load_test_environment()["FRONTDESK_TEST_REDIS_URL"]
    broken, good, unavailable = uuid4(), uuid4(), uuid4()
    ran = []

    async def one(types: tuple[str, ...], tenant: object, job: object) -> bool:
        if job == broken:
            raise RuntimeError("bug")
        if job == unavailable:
            raise OperationalError("database down")
        ran.append(job)
        return True

    async def exercise() -> None:
        stream = f"{DIAL_STREAM}:test:{uuid4()}"
        dispatch = ScreeningDispatch(url, stream, "test-consumer")
        await dispatch.redis.xgroup_create(stream, GROUP, id="0", mkstream=True)
        await dispatch.redis.xadd(stream, {"tenant": "not-a-uuid", "job": str(good)})
        for job in (broken, good, unavailable):
            await dispatch.redis.xadd(stream, {"tenant": str(uuid4()), "job": str(job)})
        worker = Worker(None, None, None, None)
        monkeypatch.setattr(worker, "one", one)
        try:
            assert not await worker.step(DIAL_JOBS, dispatch)
            assert await worker.step(DIAL_JOBS, dispatch)
            assert await worker.step(DIAL_JOBS, dispatch)
            with pytest.raises(OperationalError):
                await worker.step(DIAL_JOBS, dispatch)
            assert ran == [good]
            dead = await dispatch.redis.xrange(stream + DEAD_LETTER_SUFFIX)
            assert [fields["reason"] for _, fields in dead] == ["MALFORMED_ENTRY", "RuntimeError"]
            assert (await dispatch.redis.xpending(stream, GROUP))["pending"] == 1
            assert await dispatch.backlog() == 1
        finally:
            await dispatch.redis.delete(stream, stream + DEAD_LETTER_SUFFIX)
            await dispatch.redis.aclose()

    run(exercise())


@pytest.mark.integration
def test_dial_waits_while_every_carrier_channel_is_busy(shared_database: SharedDatabase) -> None:
    async def exercise() -> None:
        busy = await ats_booking(shared_database)
        await busy.answered()
        waiting = await ats_booking(shared_database)
        live = await waiting.attempts().live_calls()
        assert live >= 1
        calls = waiting.calls(live_settings(max_concurrent_calls=live), accepted)
        jobs = Jobs(waiting.db, ats_enabled=True)
        [row] = await waiting.rows(
            """UPDATE workflow_jobs SET run_at=now() WHERE tenant_id=%s
               AND job_type='dial_attempt' RETURNING id""",
            waiting.tenant,
        )
        job = await jobs.claim(DIAL_JOBS, waiting.tenant, row["id"])
        assert job is not None
        with pytest.raises(LinesBusy):
            await calls.dial(job, waiting.attempt)
        await Worker(jobs, calls, Screenings(waiting.db), None).execute(job, None)
        [postponed] = await waiting.rows(
            "SELECT status,attempt_count,run_at>now() AS later FROM workflow_jobs WHERE id=%s",
            row["id"],
        )
        assert postponed == {"status": "queued", "attempt_count": 0, "later": True}
        assert (await waiting.state())["attempts"] == [("queued", None)]
        roomy = waiting.calls(live_settings(max_concurrent_calls=live + 1), accepted)
        assert await roomy.dial(job, waiting.attempt)
        assert (await waiting.state())["attempts"] == [("dial_unknown", None)]

    run(exercise())


def test_dial_and_grade_pools_read_their_own_streams() -> None:
    async def exercise() -> None:
        settings = live_settings(max_concurrent_calls=5, grade_workers_min=1, grade_workers_max=3)
        worker = Worker(None, None, None, None)
        pools, monitors = stream_pools(settings, worker, SecretStr("redis://127.0.0.1:1/0"))
        assert [(pool.name, pool.minimum, pool.maximum) for pool in pools] == [
            ("dial", 1, 5),
            ("grade", 1, 3),
        ]
        assert [monitor.stream for monitor in monitors] == [
            "frontdesk:jobs:dial",
            "frontdesk:jobs:grade",
        ]
        for monitor in monitors:
            await monitor.redis.aclose()

    run(exercise())
