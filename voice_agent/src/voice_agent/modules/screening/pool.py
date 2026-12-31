"""Grow a stream's consumer tasks with its backlog and let idle ones retire."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from time import monotonic

from psycopg import Error as DatabaseError
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)
# Add a task once more entries wait than the running tasks hold in flight.
BACKLOG_PER_TASK = 1
SUPERVISE_SECONDS = 1.0
POLL_SECONDS = 0.25
type Step = Callable[[], Awaitable[bool]]


class StreamPool:
    """Keep between `minimum` and `maximum` tasks that each run `step` until it is idle."""

    def __init__(
        self,
        name: str,
        minimum: int,
        maximum: int,
        idle_seconds: float,
        consumer: Callable[[int], AbstractAsyncContextManager[Step]],
        backlog: Callable[[], Awaitable[int]],
    ) -> None:
        self.name, self.minimum, self.maximum, self.idle_seconds = (
            name,
            minimum,
            maximum,
            idle_seconds,
        )
        self.consumer, self.backlog = consumer, backlog
        self.tasks: dict[int, asyncio.Task[None]] = {}

    async def run(self) -> None:
        """Supervise until cancelled, then stop every consumer task."""
        try:
            while True:
                try:
                    await self.scale()
                except (DatabaseError, RedisError) as error:
                    logger.info(
                        "pool_unavailable",
                        extra={"queue": self.name, "error": type(error).__name__},
                    )
                await asyncio.sleep(SUPERVISE_SECONDS)
        finally:
            for task in self.tasks.values():
                task.cancel()
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    async def scale(self) -> None:
        """Restore the minimum, then add one task while the backlog outgrows the pool."""
        while len(self.tasks) < self.minimum:
            self.spawn()
        waiting = await self.backlog()
        running = len(self.tasks)
        if running >= self.maximum or waiting <= running * BACKLOG_PER_TASK:
            return
        self.spawn()
        logger.info("pool.scale_up queue=%s threads=%s backlog=%s", self.name, running + 1, waiting)

    def spawn(self) -> None:
        slot = min(set(range(self.maximum)) - self.tasks.keys())
        self.tasks[slot] = asyncio.create_task(self.consume(slot), name=f"{self.name}-{slot}")

    async def consume(self, slot: int) -> None:
        try:
            async with self.consumer(slot) as step:
                idle_since = monotonic()
                while True:
                    try:
                        busy = await step()
                    except (DatabaseError, RedisError) as error:
                        logger.info(
                            "screening_queue_unavailable",
                            extra={"queue": self.name, "error": type(error).__name__},
                        )
                        busy = False
                    if busy:
                        idle_since = monotonic()
                        continue
                    if monotonic() - idle_since >= self.idle_seconds and self.retire(slot):
                        return
                    await asyncio.sleep(POLL_SECONDS)
        except Exception as error:
            logger.error(
                "pool_consumer_failed", extra={"queue": self.name, "error": type(error).__name__}
            )
        finally:
            if self.tasks.get(slot) is asyncio.current_task():
                del self.tasks[slot]

    def retire(self, slot: int) -> bool:
        if len(self.tasks) <= self.minimum:
            return False
        del self.tasks[slot]
        logger.info("pool.cool_down queue=%s threads=%s", self.name, len(self.tasks))
        return True
