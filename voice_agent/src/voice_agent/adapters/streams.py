"""Consume the same Redis screening stream published by the ATS relay."""

from typing import cast
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.exceptions import ResponseError

STREAM = "frontdesk:jobs:screening"
GROUP = "frontdesk-workers"
RECLAIM_MS = 600_000


class ScreeningDispatch:
    def __init__(self, url: str) -> None:
        self.redis = Redis.from_url(url, decode_responses=True, socket_timeout=3, protocol=2)
        self.consumer = str(uuid4())
        self.ready = False

    async def next(self) -> tuple[str, UUID, UUID] | None:
        if not self.ready:
            try:
                await self.redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
            except ResponseError as error:
                if not str(error).startswith("BUSYGROUP"):
                    raise
            self.ready = True
        try:
            claimed = await self.redis.xautoclaim(STREAM, GROUP, self.consumer, RECLAIM_MS, count=1)
            entries = claimed[1]
            if not entries:
                streams = cast(
                    list[tuple[str, list[tuple[str, dict[str, str]]]]],
                    await self.redis.xreadgroup(GROUP, self.consumer, {STREAM: ">"}, count=1),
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
        return entry, UUID(data["tenant"]), UUID(data["job"])

    async def ack(self, entry: str) -> None:
        await self.redis.xack(STREAM, GROUP, entry)
