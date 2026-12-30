"""What the copies keep between them about connections rather than
doorbells: the live calls and who is watching them, the talk and recording
turns, a doorbell's last Wi-Fi reading, and who has a doorbell open on which
screen. Node kept all of it in its memory, because one process held every
screen (module 9 moves it; see docs/backend-rewrite-plan.md).

None of it outlives the connections it describes, so none of it is in the
database. Everything has an expiry, so nothing is left behind by a copy that
dies holding it.

Four kinds of thing, each a few Redis commands:

- **Values** under a name, as JSON text, each with a lifetime.
- **A lock** per name, for a read-change-write that two copies must not
  interleave. Held for milliseconds; one whose holder died lapses on its own.
- **Due times**, one sorted set for every timer of every doorbell: whatever
  is due is done by the sweep (liveview), whichever copy runs it.
- **Marks**, a sorted set per group whose members lapse: who has a doorbell
  open, refreshed while their screen is.

`RedisState` is the Adapter (GoF) over the copies' Redis; `MemoryState` is
the same in this process, for a single copy without Redis and for the tests.
Unlike news, this is not best-effort: what is asked of a call or a turn
depends on it, so a failure raises StateUnavailable, and the caller answers
that it can't now.
"""

import asyncio
import logging
import math
import secrets
import time
from collections.abc import AsyncGenerator, Awaitable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from typing import Protocol, cast

from redis.asyncio.cluster import RedisCluster

from porchlight.shared.redis import FAILURES, TIMEOUT_SECONDS

log = logging.getLogger(__name__)

PREFIX = "porchlight:"
"""Everything this server keeps in Redis is under it: its users may touch nothing else."""

DUE_KEY = f"{PREFIX}due"
LOCK_PREFIX = f"{PREFIX}lock:"

LOCK_HOLD = timedelta(seconds=5)
"""How long a lock is good for if its holder never lets go (it died): far
longer than anything done under one, a few round trips to Redis."""

LOCK_WAIT = timedelta(seconds=3)
"""How long to wait for a lock someone else holds before giving up."""

LOCK_RETRY_SECONDS = 0.01

_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""
"""Lets go of a lock only if it is still this holder's: one that lapsed and
was taken by someone else is theirs."""

_MARK = """
redis.call('zremrangebyscore', KEYS[1], '-inf', '(' .. ARGV[1])
redis.call('zadd', KEYS[1], ARGV[2], ARGV[3])
if redis.call('pttl', KEYS[1]) < tonumber(ARGV[4]) then
  redis.call('pexpire', KEYS[1], ARGV[4])
end
return 1
"""
"""Marks a member, in one round trip: those that lapsed go first, so the set
stays as small as the screens open; then the group lasts as long as its
longest mark, never shorter. Its expiry is relative, so Redis's clock never
meets the copies' (the marks are by the copies' clock, kept by AWS's time
service; Redis's may differ)."""


class StateUnavailable(Exception):
    """Redis couldn't be asked, or a lock couldn't be had in time."""


def clock() -> float:
    """The time as the copies share it: seconds since the epoch. The copies'
    clocks are kept by AWS's time service, well within what the timers need."""
    return time.time()


class State(Protocol):
    async def read(self, name: str) -> str | None:
        """The value under `name`, or None."""
        ...

    async def write(self, name: str, value: str, *, lasting: timedelta) -> None: ...

    async def remove(self, name: str) -> None: ...

    def locked(self, name: str) -> AbstractAsyncContextManager[None]:
        """Holds `name`'s lock for the block. Raises StateUnavailable if it
        can't be had within LOCK_WAIT."""
        ...

    async def schedule(self, what: str, at: float | None) -> None:
        """When `what` is next due, or never (None)."""
        ...

    async def due(self, at: float, *, limit: int) -> list[str]:
        """What is due by `at`, soonest first, `limit` at most. They stay due
        until they are scheduled again."""
        ...

    async def mark(self, group: str, member: str, *, until: float) -> None:
        """Puts `member` in `group` until `until`, or keeps it there longer."""
        ...

    async def unmark(self, group: str, member: str) -> None: ...

    async def marked(self, group: str, *, at: float) -> list[str]:
        """The members of `group` still in it at `at`."""
        ...


class RedisState:
    def __init__(self, redis: RedisCluster) -> None:
        self._redis = redis
        self._release = redis.register_script(_RELEASE)
        self._mark = redis.register_script(_MARK)

    async def read(self, name: str) -> str | None:
        found = await self._ask(self._redis.get(PREFIX + name))
        return found.decode() if isinstance(found, bytes) else cast(str | None, found)

    async def write(self, name: str, value: str, *, lasting: timedelta) -> None:
        await self._ask(self._redis.set(PREFIX + name, value, px=_ms(lasting)))

    async def remove(self, name: str) -> None:
        await self._ask(self._redis.delete(PREFIX + name))

    @asynccontextmanager
    async def locked(self, name: str) -> AsyncGenerator[None]:
        key, token = LOCK_PREFIX + name, secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        give_up = loop.time() + LOCK_WAIT.total_seconds()
        while not await self._ask(self._redis.set(key, token, nx=True, px=_ms(LOCK_HOLD))):
            if loop.time() >= give_up:
                raise StateUnavailable(f"{name} stayed locked for {LOCK_WAIT.total_seconds():g} s")
            await asyncio.sleep(LOCK_RETRY_SECONDS)
        try:
            yield
        finally:
            try:
                await self._ask(self._release(keys=[key], args=[token]))
            except StateUnavailable as error:
                # It lapses on its own within LOCK_HOLD.
                log.warning("Could not let go of the lock on %s: %s", name, error)

    async def schedule(self, what: str, at: float | None) -> None:
        if at is None:
            await self._ask(self._redis.zrem(DUE_KEY, what))
        else:
            await self._ask(self._redis.zadd(DUE_KEY, {what: at}))

    async def due(self, at: float, *, limit: int) -> list[str]:
        found = await self._ask(
            self._redis.zrangebyscore(DUE_KEY, "-inf", at, start=0, num=limit)  # pyright: ignore[reportUnknownMemberType]
        )
        return [_text(each) for each in cast(list[bytes | str], found)]

    async def mark(self, group: str, member: str, *, until: float) -> None:
        now = clock()
        lasting = max(1, math.ceil((until - now) * 1000))
        await self._ask(self._mark(keys=[PREFIX + group], args=[repr(now), repr(until), member, lasting]))

    async def unmark(self, group: str, member: str) -> None:
        await self._ask(self._redis.zrem(PREFIX + group, member))

    async def marked(self, group: str, *, at: float) -> list[str]:
        found = await self._ask(
            self._redis.zrangebyscore(PREFIX + group, f"({at}", "+inf")  # pyright: ignore[reportUnknownMemberType]
        )
        return [_text(each) for each in cast(list[bytes | str], found)]

    @staticmethod
    async def _ask(call: Awaitable[object]) -> object:
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                return await call
        except FAILURES as error:
            raise StateUnavailable(f"Redis: {type(error).__name__} {error}") from error


def _ms(lasting: timedelta) -> int:
    return max(1, int(lasting.total_seconds() * 1000))


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


class MemoryState:
    """The same, in this process: one copy, or a test."""

    def __init__(self) -> None:
        self._values: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._due: dict[str, float] = {}
        self._marks: dict[str, dict[str, float]] = {}

    async def read(self, name: str) -> str | None:
        found = self._values.get(name)
        if found is None:
            return None
        value, until = found
        if until <= time.monotonic():
            del self._values[name]
            return None
        return value

    async def write(self, name: str, value: str, *, lasting: timedelta) -> None:
        self._values[name] = (value, time.monotonic() + lasting.total_seconds())

    async def remove(self, name: str) -> None:
        self._values.pop(name, None)

    @asynccontextmanager
    async def locked(self, name: str) -> AsyncGenerator[None]:
        lock = self._locks.setdefault(name, asyncio.Lock())
        try:
            async with asyncio.timeout(LOCK_WAIT.total_seconds()):
                await lock.acquire()
        except TimeoutError as error:
            raise StateUnavailable(f"{name} stayed locked") from error
        try:
            yield
        finally:
            lock.release()

    async def schedule(self, what: str, at: float | None) -> None:
        if at is None:
            self._due.pop(what, None)
        else:
            self._due[what] = at

    async def due(self, at: float, *, limit: int) -> list[str]:
        ready = sorted((when, what) for what, when in self._due.items() if when <= at)
        return [what for _, what in ready[:limit]]

    async def mark(self, group: str, member: str, *, until: float) -> None:
        now = clock()
        members = self._marks.setdefault(group, {})
        for lapsed in [m for m, at in members.items() if at <= now]:
            del members[lapsed]
        members[member] = until

    async def unmark(self, group: str, member: str) -> None:
        members = self._marks.get(group)
        if members is not None:
            members.pop(member, None)
            if not members:
                del self._marks[group]

    async def marked(self, group: str, *, at: float) -> list[str]:
        return [member for member, until in self._marks.get(group, {}).items() if until > at]
