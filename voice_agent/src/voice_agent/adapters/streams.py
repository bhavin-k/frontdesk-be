"""Consume the dial and grade streams published by the ATS scheduler."""

import logging
from typing import cast
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import ResponseError
from redis.typing import EncodableT, FieldT

logger = logging.getLogger(__name__)
DIAL_STREAM = "frontdesk:jobs:dial"
GRADE_STREAM = "frontdesk:jobs:grade"
GROUP = "frontdesk-workers"
RECLAIM_MS = 600_000
DEAD_LETTER_SUFFIX = ":dead"
DEAD_LETTER_MAXLEN = 10_000
LAG_SCAN_LIMIT = 50


class ScreeningDispatch:
    def __init__(self, url: str, stream: str, consumer: str) -> None:
        self.redis = Redis.from_url(url, decode_responses=True, socket_timeout=3, protocol=2)
        self.stream, self.consumer = stream, consumer
        self.ready = False

    async def next(self) -> tuple[str, UUID, UUID] | None:
        if not self.ready:
            try:
                await self.redis.xgroup_create(self.stream, GROUP, id="0", mkstream=True)
            except ResponseError as error:
                if not str(error).startswith("BUSYGROUP"):
                    raise
            self.ready = True
        try:
            claimed = await self.redis.xautoclaim(
                self.stream, GROUP, self.consumer, RECLAIM_MS, count=1
            )
            entries = claimed[1]
            if not entries:
                streams = cast(
                    list[tuple[str, list[tuple[str, dict[str, str]]]]],
                    await self.redis.xreadgroup(GROUP, self.consumer, {self.stream: ">"}, count=1),
                )
                entries = streams[0][1] if streams else []
        except ResponseError as error:
            if "NOGROUP" not in str(error):
                raise
            self.ready = False
            return None
        if not entries:
            return None
        entry, data = entries[0]
        try:
            return entry, UUID(data["tenant"]), UUID(data["job"])
        except (KeyError, TypeError, ValueError):
            await self.dead_letter(entry, data or {}, "MALFORMED_ENTRY")
            return None

    async def ack(self, entry: str) -> None:
        await self.redis.xack(self.stream, GROUP, entry)

    async def dead_letter(self, entry: str, data: dict[str, str], reason: str) -> None:
        """Park an entry that cannot be run so one bad job never stops its consumer."""
        logger.error(
            "stream_dead_letter", extra={"stream": self.stream, "entry": entry, "reason": reason}
        )
        body: dict[FieldT, EncodableT] = {key: value for key, value in data.items()}
        body.update(entry=entry, reason=reason)
        await self.redis.xadd(
            self.stream + DEAD_LETTER_SUFFIX, body, maxlen=DEAD_LETTER_MAXLEN, approximate=True
        )
        await self.ack(entry)

    async def backlog(self) -> int:
        """Count entries waiting for delivery plus those delivered but not yet acknowledged."""
        try:
            groups = await self.redis.xinfo_groups(self.stream)
        except ResponseError:
            return 0
        for group in groups:
            if group["name"] == GROUP:
                lag = group.get("lag")
                if lag is None:
                    # Redis cannot compute the lag after trimming; count past the last delivery.
                    after = "(" + group["last-delivered-id"]
                    entries = await self.redis.xrange(self.stream, min=after, count=LAG_SCAN_LIMIT)
                    lag = len(entries or [])
                return int(lag) + int(group["pending"])
        # No consumer has joined yet, so every entry is still waiting.
        return int(await self.redis.xlen(self.stream))
