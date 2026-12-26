"""What the copies share through Redis: live news for the browsers' sockets,
and leases, so that one copy does a job meant to be done once.

Redis is ElastiCache Serverless for Valkey in AWS, and a one-node cluster on
the bench (contract-tests/bench). Serverless is a cluster behind a single
address, so the client is a cluster client in both places.

Both are best-effort, and neither can fail a request. News that can't be
published is logged and dropped: a browser has what it missed the next time
it loads the page or reconnects, as when a server restarts. A lease that
can't be asked for is granted, because the only jobs behind one are those
that are harmless to run twice (the hourly clean-up); the lease saves the
work, it doesn't make it safe.
"""

import asyncio
import json
import logging
import secrets
from collections.abc import Mapping
from datetime import timedelta
from typing import Protocol

from bson import ObjectId
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import RedisClusterException, RedisError

log = logging.getLogger(__name__)

NEWS_CHANNEL = "porchlight:browsers"
"""Where live news is published, as `{"doorbell": "<id>", "frame": {...}}`.
Node listens here while it holds the sockets (src/signaling/news.js)."""

LEASE_PREFIX = "porchlight:lease:"

TIMEOUT_SECONDS = 2.0
"""The longest a request waits on Redis. It answers in about a millisecond;
anything slower is a fault, and the request goes on without it."""

_FAILURES = (RedisError, RedisClusterException, OSError, TimeoutError)
"""What a call to Redis raises when it can't be reached or answer. Anything
else is a bug here, and is left to fail loudly."""


def connect(url: str) -> RedisCluster:
    """The client. It connects on its first command, not now, so the server
    starts (and answers its health check) while Redis can't be reached."""
    return RedisCluster.from_url(
        url,
        socket_timeout=TIMEOUT_SECONDS,
        socket_connect_timeout=TIMEOUT_SECONDS,
        # Ours, not the redis library's default name, in CLIENT LIST.
        client_name="porchlight-server",
    )


class News(Protocol):
    """Live news for everyone with a doorbell open: the Observer pattern
    (GoF) across processes. A module says what happened; whoever holds those
    browsers' sockets (Node, while the backend is rewritten) passes it on.
    The modules see this call, not Redis, so the tests listen in memory."""

    async def tell(self, doorbell: ObjectId, frame: Mapping[str, object]) -> None:
        """Passes `frame` to every browser socket open on `doorbell`. Never raises."""
        ...


class RedisNews:
    def __init__(self, redis: RedisCluster) -> None:
        self._redis = redis

    async def tell(self, doorbell: ObjectId, frame: Mapping[str, object]) -> None:
        message = json.dumps({"doorbell": str(doorbell), "frame": frame}, separators=(",", ":"))
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                # Sharded pub/sub: what ElastiCache Serverless runs inside, and
                # what spreads across a cluster's shards as it grows.
                await self._redis.spublish(NEWS_CHANNEL, message)
        except _FAILURES as error:
            log.warning("Live news for %s not published (%s): %s", doorbell, frame.get("type"), error)


class NoNews:
    """Without Redis: nobody would hear it."""

    async def tell(self, doorbell: ObjectId, frame: Mapping[str, object]) -> None:
        return None


class Leases:
    """Who does a job this time, among the copies. Each copy asks; the first
    to ask holds the lease until it ends, and the rest are told no."""

    def __init__(self, redis: RedisCluster | None) -> None:
        self._redis = redis
        # Only for telling the copies apart when looking at Redis by hand.
        self._holder = secrets.token_hex(6)

    async def claim(self, name: str, *, lasting: timedelta) -> bool:
        """Whether this copy should do `name` now. True without Redis (one copy),
        and True when Redis can't be asked (see the module's docstring)."""
        if self._redis is None:
            return True
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                taken = await self._redis.set(
                    f"{LEASE_PREFIX}{name}", self._holder, nx=True, px=int(lasting.total_seconds() * 1000)
                )
        except _FAILURES as error:
            log.warning("Could not ask Redis for the %s lease, so doing it anyway: %s", name, error)
            return True
        return bool(taken)
