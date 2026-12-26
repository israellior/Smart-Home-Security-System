"""Live news and leases (shared/redis.py): what's published and where, and
that Redis failing never fails a request or stops a job.

Most of these use a stand-in for the client. The last two go through a real
Redis: the bench's one-node cluster (contract-tests/bench, port 26379), or
PORCHLIGHT_TEST_REDIS_URL. Without one they're skipped.
"""

import asyncio
import json
import os
import secrets
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, cast

import pytest
from bson import ObjectId
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisClusterException, RedisClusterUnreachableError, RedisError

from porchlight.shared import redis as shared_redis
from porchlight.shared.redis import LEASE_PREFIX, NEWS_CHANNEL, Leases, RedisNews, connect

REDIS = os.environ.get("PORCHLIGHT_TEST_REDIS_URL", "redis://127.0.0.1:26379")
REQUIRE_REDIS = os.environ.get("PORCHLIGHT_TEST_REQUIRE_REDIS") == "1"


class StandIn:
    """The calls RedisNews and Leases make, remembered. `fails` raises that
    error instead; `hangs` never answers."""

    def __init__(self, *, fails: Exception | None = None, hangs: bool = False, taken: bool = False) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._fails, self._hangs, self._taken = fails, hangs, taken

    async def _answer(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any], result: Any) -> Any:
        self.calls.append((name, args, kwargs))
        if self._fails is not None:
            raise self._fails
        if self._hangs:
            await asyncio.sleep(60)
        return result

    async def spublish(self, *args: Any, **kwargs: Any) -> int:
        return await self._answer("spublish", args, kwargs, 1)

    async def set(self, *args: Any, **kwargs: Any) -> bool | None:
        return await self._answer("set", args, kwargs, None if self._taken else True)


def client(stand_in: StandIn) -> RedisCluster:
    return cast(RedisCluster, stand_in)


# How Redis fails: a node that can't be reached, and the whole cluster that
# can't (not a RedisError in redis-py: RedisClusterException is its own).
FAILURES = pytest.mark.parametrize(
    "error",
    [
        RedisConnectionError("Redis can't be reached"),
        RedisClusterUnreachableError("Redis Cluster cannot be connected"),
    ],
    ids=["node", "cluster"],
)


# News


def test_news_goes_to_the_browsers_channel_with_its_doorbell() -> None:
    redis, doorbell = StandIn(), ObjectId()

    asyncio.run(RedisNews(client(redis)).tell(doorbell, {"type": "event", "event": {"eventId": "e1"}}))

    [(name, (channel, message), _)] = redis.calls
    assert (name, channel) == ("spublish", NEWS_CHANNEL)
    # What Node's news.js reads.
    assert json.loads(message) == {
        "doorbell": str(doorbell),
        "frame": {"type": "event", "event": {"eventId": "e1"}},
    }


@FAILURES
def test_news_that_cant_be_published_is_logged_and_dropped(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    asyncio.run(RedisNews(client(StandIn(fails=error))).tell(ObjectId(), {"type": "clip"}))

    assert "Live news" in caplog.text
    assert "(clip)" in caplog.text


def test_news_gives_up_on_a_redis_that_doesnt_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(shared_redis, "TIMEOUT_SECONDS", 0.05)

    asyncio.run(
        asyncio.wait_for(RedisNews(client(StandIn(hangs=True))).tell(ObjectId(), {"type": "event"}), 5)
    )

    assert "not published" in caplog.text


def test_a_bug_in_news_isnt_swallowed() -> None:
    """Only Redis's own failures are best-effort; anything else is a bug."""

    class Broken(StandIn):
        async def spublish(self, *args: Any, **kwargs: Any) -> int:
            raise TypeError("a bug")

    with pytest.raises(TypeError):
        asyncio.run(RedisNews(client(Broken())).tell(ObjectId(), {"type": "event"}))


# Leases


def test_without_redis_every_lease_is_granted() -> None:
    assert asyncio.run(Leases(None).claim("job", lasting=timedelta(minutes=1))) is True


def test_a_lease_is_one_set_if_not_there_that_ends_on_its_own() -> None:
    redis = StandIn()

    granted = asyncio.run(Leases(client(redis)).claim("retention-sweep", lasting=timedelta(minutes=55)))

    assert granted is True
    [(name, (key, holder), options)] = redis.calls
    assert (name, key) == ("set", f"{LEASE_PREFIX}retention-sweep")
    assert isinstance(holder, str)
    assert holder
    assert options == {"nx": True, "px": 55 * 60 * 1000}


def test_a_lease_another_copy_holds_is_refused() -> None:
    assert (
        asyncio.run(Leases(client(StandIn(taken=True))).claim("job", lasting=timedelta(minutes=1))) is False
    )


@FAILURES
def test_a_lease_redis_cant_be_asked_for_is_granted(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    granted = asyncio.run(Leases(client(StandIn(fails=error))).claim("job", lasting=timedelta(minutes=1)))

    assert granted is True
    assert "doing it anyway" in caplog.text


# A real Redis


@pytest.fixture
def anyio_backend() -> str:
    """anyio's pytest plugin (it comes with FastAPI) runs these on asyncio."""
    return "asyncio"


@pytest.fixture
async def real_redis() -> AsyncIterator[RedisCluster]:
    cluster = connect(REDIS)
    try:
        await asyncio.wait_for(cluster.ping(), 3)  # pyright: ignore[reportUnknownMemberType]
    except RedisError, RedisClusterException, OSError, TimeoutError:
        await cluster.aclose()
        if REQUIRE_REDIS:
            raise
        pytest.skip(f"needs a Redis at {REDIS}: start the bench or set PORCHLIGHT_TEST_REDIS_URL")
    yield cluster
    await cluster.aclose()


@pytest.mark.anyio
async def test_a_lease_on_a_real_redis_goes_to_the_first_to_ask(real_redis: RedisCluster) -> None:
    name = f"test-{secrets.token_hex(4)}"
    one, other = Leases(real_redis), Leases(real_redis)

    first = await one.claim(name, lasting=timedelta(seconds=5))
    second = await other.claim(name, lasting=timedelta(seconds=5))

    assert (first, second) == (True, False)
    await real_redis.delete(f"{LEASE_PREFIX}{name}")


@pytest.mark.anyio
async def test_news_on_a_real_redis_reaches_a_listener(real_redis: RedisCluster) -> None:
    """As Node listens: a sharded subscription to the channel."""
    # redis-py leaves these calls' options untyped.
    listener = Redis.from_url(REDIS)  # pyright: ignore[reportUnknownMemberType]
    subscription = listener.pubsub()  # pyright: ignore[reportUnknownMemberType]
    await subscription.ssubscribe(NEWS_CHANNEL)
    doorbell = ObjectId()
    try:
        # ssubscribe only sends the command. Until Redis confirms it, news
        # published from another connection can go out before the listener
        # is in place, and never arrive.
        confirmed: dict[str, Any] | None = None
        async with asyncio.timeout(3):
            while confirmed is None:
                confirmed = cast(dict[str, Any] | None, await subscription.get_sharded_message(timeout=1))
        assert confirmed["type"] == "ssubscribe"

        await RedisNews(real_redis).tell(doorbell, {"type": "event"})

        heard: dict[str, Any] | None = None
        async with asyncio.timeout(3):
            while heard is None:
                message = cast(
                    dict[str, Any] | None,
                    await subscription.get_sharded_message(ignore_subscribe_messages=True, timeout=1),
                )
                if message and json.loads(message["data"])["doorbell"] == str(doorbell):
                    heard = json.loads(message["data"])
        assert heard["frame"] == {"type": "event"}
    finally:
        await subscription.aclose()
        await listener.aclose()
