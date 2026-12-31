"""Relay due jobs to their queues and schedule mailbox polls from a single leader."""

import logging
from collections.abc import Callable
from time import monotonic
from uuid import uuid4

from redis import Redis

from recruitment.common.services.database import SharedDatabase
from recruitment.modules.email.services.gmail_polling import schedule as schedule_gmail
from recruitment.modules.email.services.outlook_polling import POLL_SECONDS, schedule
from recruitment.modules.workflow.adapters.streams import StreamDispatch

logger = logging.getLogger(__name__)
LEADER_KEY = "frontdesk:scheduler:leader"
LEADER_SECONDS = 15
RETENTION_SECONDS = 24 * 60 * 60
RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""
RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class LeaderLock:
    """Hold a Redis lease that another scheduler takes over once it expires."""

    def __init__(self, redis: Redis, key: str = LEADER_KEY, seconds: int = LEADER_SECONDS) -> None:
        self.redis, self.key, self.seconds = redis, key, seconds
        self.token = uuid4().hex

    def hold(self) -> bool:
        """Renew the lease this process holds, or take it if no one holds it."""
        if self.redis.eval(RENEW, 1, self.key, self.token, self.seconds):
            return True
        return bool(self.redis.set(self.key, self.token, nx=True, ex=self.seconds))

    def release(self) -> None:
        self.redis.eval(RELEASE, 1, self.key, self.token)


class Scheduler:
    """Publish every queue's due jobs while this process leads.

    A stalled leader can overlap with its successor for a moment; that is harmless because the
    relay publishes each job generation once and workers lease jobs in the database.
    """

    def __init__(
        self,
        database: SharedDatabase,
        dispatch: StreamDispatch,
        lock: LeaderLock,
        *,
        poll_mail: bool,
        retention: Callable[[], bool] | None = None,
    ) -> None:
        self.database, self.dispatch, self.lock = database, dispatch, lock
        self.poll_mail = poll_mail
        self.retention = retention
        self.leading = False
        self.next_mailbox_poll = 0.0
        self.next_retention = 0.0

    def tick(self) -> bool:
        """Run one relay pass if this process leads; return whether it does."""
        if not self.lock.hold():
            if self.leading:
                logger.warning("scheduler.standby")
            self.leading = False
            return False
        if not self.leading:
            logger.info("scheduler.leader")
            self.leading = True
        if self.poll_mail and monotonic() >= self.next_mailbox_poll:
            schedule(self.database)
            schedule_gmail(self.database)
            self.next_mailbox_poll = monotonic() + POLL_SECONDS
        self.dispatch.publish_due()
        if self.retention and monotonic() >= self.next_retention:
            # Once a day, and again on the next pass while a full batch keeps coming back.
            self.next_retention = monotonic() + RETENTION_SECONDS
            if self.retention():
                self.next_retention = 0.0
        return True
