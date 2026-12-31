"""Grow a queue's consumer threads with its backlog and let idle ones retire."""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from threading import Event, Lock, Thread, current_thread
from time import monotonic

from redis.exceptions import RedisError

from recruitment.core.errors import AppError

logger = logging.getLogger(__name__)
# Add a thread once more entries wait than the running threads hold in flight.
BACKLOG_PER_THREAD = 1
# Docker stops a container 10 seconds after SIGTERM; unfinished leases are retried later.
STOP_JOIN_SECONDS = 8
type Step = Callable[[], bool]


@dataclass(frozen=True, slots=True)
class PoolSize:
    minimum: int
    maximum: int


class ElasticPool:
    """Keep between `minimum` and `maximum` threads that each run `step` until it is idle."""

    def __init__(
        self,
        queue: str,
        size: PoolSize,
        idle_seconds: float,
        consumer: Callable[[int], AbstractContextManager[Step]],
        backlog: Callable[[], int],
        *,
        poll_seconds: float,
    ) -> None:
        self.queue, self.size, self.idle_seconds = queue, size, idle_seconds
        self.consumer, self.backlog, self.poll_seconds = consumer, backlog, poll_seconds
        self.lock = Lock()
        self.stopping = Event()
        self.workers: dict[int, Thread] = {}

    @property
    def threads(self) -> int:
        with self.lock:
            return len(self.workers)

    def scale(self) -> None:
        """Restore the minimum, then add one thread while the backlog outgrows the pool."""
        waiting = self.backlog()
        with self.lock:
            while len(self.workers) < self.size.minimum:
                self.spawn()
            running = len(self.workers)
            if running >= self.size.maximum or waiting <= running * BACKLOG_PER_THREAD:
                return
            self.spawn()
        logger.info(
            "pool.scale_up queue=%s threads=%s backlog=%s", self.queue, running + 1, waiting
        )

    def stop(self) -> None:
        self.stopping.set()
        with self.lock:
            workers = list(self.workers.values())
        deadline = monotonic() + STOP_JOIN_SECONDS
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - monotonic()))

    def spawn(self) -> None:
        """Start a thread in the lowest free slot; the caller holds the lock."""
        slot = min(set(range(self.size.maximum)) - self.workers.keys())
        worker = Thread(target=self.run, args=(slot,), name=f"{self.queue}-{slot}", daemon=True)
        self.workers[slot] = worker
        worker.start()

    def run(self, slot: int) -> None:
        try:
            with self.consumer(slot) as step:
                idle_since = monotonic()
                while not self.stopping.is_set():
                    try:
                        busy = step()
                    except (AppError, RedisError) as error:
                        logger.warning(
                            "pool.queue_unavailable queue=%s error=%s",
                            self.queue,
                            type(error).__name__,
                        )
                        busy = False
                    if busy:
                        idle_since = monotonic()
                        continue
                    if monotonic() - idle_since >= self.idle_seconds and self.retire(slot):
                        return
                    self.stopping.wait(self.poll_seconds)
        except Exception as error:
            logger.error(
                "pool.consumer_failed queue=%s slot=%s error=%s",
                self.queue,
                slot,
                type(error).__name__,
            )
        finally:
            with self.lock:
                # A retired slot may already belong to a newer thread.
                if self.workers.get(slot) is current_thread():
                    del self.workers[slot]

    def retire(self, slot: int) -> bool:
        with self.lock:
            if len(self.workers) <= self.size.minimum:
                return False
            self.workers.pop(slot)
            remaining = len(self.workers)
        logger.info("pool.cool_down queue=%s threads=%s", self.queue, remaining)
        return True
