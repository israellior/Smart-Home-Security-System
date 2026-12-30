"""What the copies keep between them (shared/state.py): values with a
lifetime, a lock per name, the due list and the marks, the same whether it
is Redis or this process's memory; and Redis failing as StateUnavailable.

Each behaviour runs on MemoryState and on RedisState over a real Redis: the
bench's one-node cluster (contract-tests/bench, port 26379), or
PORCHLIGHT_TEST_REDIS_URL. Without one the Redis half is skipped.
"""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, cast

import pytest
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisClusterException, RedisError

from porchlight.shared import state as shared_state
from porchlight.shared.redis import connect
from porchlight.shared.state import (
    DUE_KEY,
    LOCK_PREFIX,
    PREFIX,
    MemoryState,
    RedisState,
    State,
    StateUnavailable,
    clock,
)

REDIS = os.environ.get("PORCHLIGHT_TEST_REDIS_URL", "redis://127.0.0.1:26379")
REQUIRE_REDIS = os.environ.get("PORCHLIGHT_TEST_REQUIRE_REDIS") == "1"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def reach_redis() -> RedisCluster:
    cluster = connect(REDIS)
    try:
        await asyncio.wait_for(cluster.ping(), 3)  # pyright: ignore[reportUnknownMemberType]
    except RedisError, RedisClusterException, OSError, TimeoutError:
        await cluster.aclose()
        if REQUIRE_REDIS:
            raise
        pytest.skip(f"needs a Redis at {REDIS}: start the bench or set PORCHLIGHT_TEST_REDIS_URL")
    return cluster


@pytest.fixture
async def real_redis() -> AsyncIterator[RedisCluster]:
    cluster = await reach_redis()
    yield cluster
    await cluster.aclose()


@pytest.fixture(params=["memory", "redis"])
async def state(request: pytest.FixtureRequest) -> AsyncIterator[State]:
    if request.param == "memory":
        yield MemoryState()
        return
    cluster = await reach_redis()
    yield RedisState(cluster)
    await cluster.aclose()


def a_name(kind: str = "test") -> str:
    """A name of this test's own, so runs never meet."""
    return f"{kind}:{secrets.token_hex(6)}"


@pytest.mark.anyio
async def test_a_value_is_kept_for_its_lifetime_then_gone(state: State) -> None:
    name = a_name()
    assert await state.read(name) is None

    await state.write(name, '{"a":1}', lasting=timedelta(milliseconds=200))
    assert await state.read(name) == '{"a":1}'
    await state.write(name, '{"a":2}', lasting=timedelta(milliseconds=200))
    assert await state.read(name) == '{"a":2}'

    await asyncio.sleep(0.4)
    assert await state.read(name) is None


@pytest.mark.anyio
async def test_a_removed_value_is_gone_and_removing_nothing_is_fine(state: State) -> None:
    name = a_name()
    await state.write(name, "x", lasting=timedelta(seconds=30))
    await state.remove(name)
    await state.remove(name)
    assert await state.read(name) is None


@pytest.mark.anyio
async def test_a_lock_lets_one_holder_in_at_a_time(state: State) -> None:
    name = a_name("doorbell")
    inside: list[str] = []
    order: list[str] = []

    async def hold(who: str) -> None:
        async with state.locked(name):
            inside.append(who)
            assert len(inside) == 1, "two holders at once"
            order.append(f"{who} in")
            await asyncio.sleep(0.05)
            order.append(f"{who} out")
            inside.remove(who)

    await asyncio.gather(hold("one"), hold("other"))

    assert order in (
        ["one in", "one out", "other in", "other out"],
        ["other in", "other out", "one in", "one out"],
    )


@pytest.mark.anyio
async def test_a_lock_is_let_go_when_the_block_fails(state: State) -> None:
    name = a_name("doorbell")
    with pytest.raises(LookupError):
        async with state.locked(name):
            raise LookupError
    async with asyncio.timeout(1):
        async with state.locked(name):
            pass


@pytest.mark.anyio
async def test_a_lock_held_too_long_is_given_up_on(state: State, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shared_state, "LOCK_WAIT", timedelta(milliseconds=100))
    name = a_name("doorbell")
    held, done = asyncio.Event(), asyncio.Event()

    async def holder() -> None:
        async with state.locked(name):
            held.set()
            await done.wait()

    task = asyncio.create_task(holder())
    await held.wait()
    with pytest.raises(StateUnavailable):
        async with state.locked(name):
            pass
    done.set()
    await task


@pytest.mark.anyio
async def test_due_lists_what_is_due_soonest_first_up_to_the_limit(state: State) -> None:
    # Due times far in the past, so nothing another test left is older.
    base = 1000.0 + secrets.randbelow(1000) / 1000
    early, middle, late, never = (a_name("call") for _ in range(4))
    await state.schedule(late, base + 3)
    await state.schedule(early, base + 1)
    await state.schedule(middle, base + 2)
    await state.schedule(never, base + 100)

    found = await state.due(base + 3, limit=1000)
    assert [what for what in found if what in (early, middle, late, never)] == [early, middle, late]
    assert (await state.due(base + 1.5, limit=1000))[-1] == early

    # Done items stay due until scheduled again (or never).
    await state.schedule(early, None)
    await state.schedule(middle, base + 50)
    found = await state.due(base + 3, limit=1000)
    assert early not in found
    assert middle not in found
    assert late in found

    for what in (early, middle, late, never):
        await state.schedule(what, None)


@pytest.mark.anyio
async def test_due_stops_at_the_limit(state: State) -> None:
    base = 500.0 + secrets.randbelow(1000) / 1000
    mine = [a_name("call") for _ in range(3)]
    for n, what in enumerate(mine):
        await state.schedule(what, base + n / 10)
    try:
        assert len(await state.due(base + 1, limit=2)) == 2
    finally:
        for what in mine:
            await state.schedule(what, None)


@pytest.mark.anyio
async def test_marks_last_until_their_time_or_until_taken_off(state: State) -> None:
    group = a_name("screens")
    now = clock()
    await state.mark(group, "u1:a", until=now + 30)
    await state.mark(group, "u1:b", until=now + 30)
    await state.mark(group, "u2:c", until=now + 0.2)

    assert sorted(await state.marked(group, at=now)) == ["u1:a", "u1:b", "u2:c"]
    assert sorted(await state.marked(group, at=now + 1)) == ["u1:a", "u1:b"]

    await state.unmark(group, "u1:a")
    await state.unmark(group, "nobody")
    assert sorted(await state.marked(group, at=now)) == ["u1:b", "u2:c"]

    # Marking again keeps it longer.
    await state.mark(group, "u2:c", until=now + 60)
    assert "u2:c" in await state.marked(group, at=now + 1)


@pytest.mark.anyio
async def test_an_empty_group_has_nobody(state: State) -> None:
    assert await state.marked(a_name("screens"), at=clock()) == []


# Redis only: what it is underneath.


@pytest.mark.anyio
async def test_everything_on_redis_is_under_the_servers_prefix(real_redis: RedisCluster) -> None:
    state = RedisState(real_redis)
    name, group, what = a_name(), a_name("screens"), a_name("call")

    await state.write(name, "x", lasting=timedelta(seconds=30))
    await state.schedule(what, 1.0)
    await state.mark(group, "u1:a", until=clock() + 30)

    assert await real_redis.get(PREFIX + name) == b"x"
    assert 0 < await real_redis.pttl(PREFIX + name) <= 30_000
    assert await real_redis.zscore(DUE_KEY, what) == 1.0
    assert await real_redis.zscore(PREFIX + group, "u1:a") is not None
    # The group goes on its own when its last mark would have.
    assert 0 < await real_redis.pttl(PREFIX + group) <= 31_000

    await real_redis.delete(PREFIX + name, PREFIX + group)
    await real_redis.zrem(DUE_KEY, what)


@pytest.mark.anyio
async def test_marking_drops_the_marks_that_lapsed(real_redis: RedisCluster) -> None:
    state = RedisState(real_redis)
    group = a_name("screens")
    await real_redis.zadd(PREFIX + group, {"u9:gone": clock() - 60})

    await state.mark(group, "u1:a", until=clock() + 30)

    assert await real_redis.zscore(PREFIX + group, "u9:gone") is None
    await real_redis.delete(PREFIX + group)


@pytest.mark.anyio
async def test_a_lock_whose_holder_died_lapses_and_a_late_holder_cant_free_the_next_ones(
    real_redis: RedisCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared_state, "LOCK_HOLD", timedelta(milliseconds=150))
    state = RedisState(real_redis)
    name = a_name("doorbell")
    key = LOCK_PREFIX + name

    # A copy that died holding it: the lock is there, nobody lets go.
    await real_redis.set(key, "died", px=150)
    async with asyncio.timeout(2):
        async with state.locked(name):
            token = await real_redis.get(key)
            assert token not in (None, b"died")
    assert await real_redis.get(key) is None

    # The slow holder: its lock lapsed and another took it. Letting go must
    # leave the other's alone.
    async with state.locked(name):
        await asyncio.sleep(0.25)
        await real_redis.set(key, "other", px=5000)
    assert await real_redis.get(key) == b"other"
    await real_redis.delete(key)


class FailingRedis:
    """A Redis that fails every call, as one that is away does."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def register_script(self, script: str) -> Any:
        async def run(**kwargs: Any) -> Any:
            raise self._error

        return run

    def __getattr__(self, name: str) -> Any:
        async def fails(*args: Any, **kwargs: Any) -> Any:
            raise self._error

        return fails


@pytest.mark.anyio
async def test_redis_failing_is_state_unavailable_whatever_is_asked() -> None:
    state = RedisState(cast(RedisCluster, FailingRedis(RedisConnectionError("away"))))
    asks = [
        state.read("x"),
        state.write("x", "y", lasting=timedelta(seconds=1)),
        state.remove("x"),
        state.schedule("x", 1.0),
        state.schedule("x", None),
        state.due(1.0, limit=1),
        state.mark("g", "m", until=1.0),
        state.unmark("g", "m"),
        state.marked("g", at=1.0),
    ]
    for ask in asks:
        with pytest.raises(StateUnavailable):
            await ask
    with pytest.raises(StateUnavailable):
        async with state.locked("x"):
            pass


@pytest.mark.anyio
async def test_a_redis_that_never_answers_is_given_up_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shared_state, "TIMEOUT_SECONDS", 0.05)

    class Hangs(FailingRedis):
        def __getattr__(self, name: str) -> Any:
            async def hangs(*args: Any, **kwargs: Any) -> Any:
                await asyncio.sleep(60)

            return hangs

    state = RedisState(cast(RedisCluster, Hangs(RedisConnectionError())))
    async with asyncio.timeout(2):
        with pytest.raises(StateUnavailable):
            await state.read("x")


@pytest.mark.anyio
async def test_a_bug_is_not_redis_failing() -> None:
    state = RedisState(cast(RedisCluster, FailingRedis(KeyError("a bug"))))
    with pytest.raises(KeyError):
        await state.read("x")
