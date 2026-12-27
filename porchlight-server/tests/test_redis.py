"""Live news and leases (shared/redis.py): what's published and where, and
that Redis failing never fails a request or stops a job; and the AWS pass
the server signs in to Redis with.

Most of these use a stand-in for the client. The last three go through a
real Redis: the bench's one-node cluster (contract-tests/bench, port 26379),
or PORCHLIGHT_TEST_REDIS_URL. Without one they're skipped.
"""

import asyncio
import json
import os
import secrets
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any, cast
from urllib.parse import parse_qs

import botocore.auth
import pytest
from botocore.credentials import Credentials, ReadOnlyCredentials
from botocore.exceptions import CredentialRetrievalError
from bson import ObjectId
from pydantic import SecretStr
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster
from redis.exceptions import (
    AuthenticationError,
    NoPermissionError,
    RedisClusterException,
    RedisClusterUnreachableError,
    RedisError,
)
from redis.exceptions import ConnectionError as RedisConnectionError

from porchlight.shared import redis as shared_redis
from porchlight.shared.redis import LEASE_PREFIX, NEWS_CHANNEL, AwsPass, Leases, RedisNews, aws_pass, connect
from porchlight.shared.settings import Settings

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


# Signing in with AWS

EXAMPLE_KEYS = ReadOnlyCredentials(
    "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "session/token+example="
)

NODES_SIGNATURE = "9893efb4b7baf41baa5a1585cfc8651f555a1f2a3ad99e053869046daff8e460"
"""The signature Node's awsPass.js gives for the same request, keys and
moment (test/awsPass.test.js holds it too): two signing libraries, one pass."""


def clock_at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    """botocore's signing clock, stopped at `moment` (UTC without a zone, as botocore keeps it)."""

    def now(remove_tzinfo: bool = True) -> datetime:
        return moment

    monkeypatch.setattr(botocore.auth, "get_current_datetime", now)


def fields(a_pass: str) -> tuple[str, dict[str, str]]:
    host, _, query = a_pass.partition("/?")
    return host, {name: values[0] for name, values in parse_qs(query).items()}


def test_a_pass_is_a_request_to_connect_signed_as_node_signs_it(monkeypatch: pytest.MonkeyPatch) -> None:
    clock_at(monkeypatch, datetime(2026, 12, 26, 8))

    a_pass = aws_pass(
        user="porchlight-server", cache="Porchlight", region="eu-west-1", credentials=EXAMPLE_KEYS
    )

    assert a_pass.startswith("porchlight/?")
    assert a_pass.endswith(f"&X-Amz-Signature={NODES_SIGNATURE}")
    assert fields(a_pass) == (
        "porchlight",
        {
            "Action": "connect",
            "User": "porchlight-server",
            "ResourceType": "ServerlessCache",
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": "AKIDEXAMPLE/20261226/eu-west-1/elasticache/aws4_request",
            "X-Amz-Date": "20261226T080000Z",
            "X-Amz-Expires": "900",
            "X-Amz-SignedHeaders": "host",
            "X-Amz-Security-Token": "session/token+example=",
            "X-Amz-Signature": NODES_SIGNATURE,
        },
    )


def test_every_sign_in_shows_a_pass_made_then(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "session/token+example=")
    sign_in = AwsPass(user="porchlight-server", cache="porchlight", region="eu-west-1", credentials=keys)

    clock_at(monkeypatch, datetime(2026, 12, 26, 8))
    user, first = asyncio.run(sign_in.get_credentials_async())
    clock_at(monkeypatch, datetime(2026, 12, 26, 20))
    _, later = sign_in.get_credentials()

    assert user == "porchlight-server"
    assert fields(first)[1]["X-Amz-Date"] == "20261226T080000Z"
    assert fields(later)[1]["X-Amz-Date"] == "20261226T200000Z"


def test_no_aws_credentials_is_redis_failing_not_a_bug() -> None:
    """A Redis failure, so news is dropped and a lease granted (_FAILURES),
    rather than an error that fails the request."""

    class Unreachable(Credentials):
        def get_frozen_credentials(self) -> ReadOnlyCredentials:
            raise CredentialRetrievalError(provider="container-role", error_msg="no answer")

    sign_in = AwsPass(
        user="porchlight-server", cache="porchlight", region="eu-west-1", credentials=Unreachable("a", "b")
    )

    with pytest.raises(AuthenticationError, match="No AWS credentials"):
        sign_in.get_credentials()
    assert issubclass(AuthenticationError, RedisError)


def test_signing_in_with_aws_takes_the_user_from_the_address() -> None:
    cluster = connect(
        "rediss://porchlight-server@porchlight-abc.serverless.euw1.cache.amazonaws.com:6379",
        iam_cache="porchlight",
        region="eu-west-1",
    )

    assert isinstance(cluster.connection_kwargs["credential_provider"], AwsPass)
    assert cluster.connection_kwargs.get("username") is None
    assert list(cluster.nodes_manager.startup_nodes) == [
        "porchlight-abc.serverless.euw1.cache.amazonaws.com:6379"
    ]


def test_without_a_cache_there_is_no_aws_sign_in() -> None:
    assert connect("redis://127.0.0.1:26379").connection_kwargs.get("credential_provider") is None


@pytest.mark.parametrize(
    ("url", "region"),
    [
        ("rediss://cache.example:6379", "eu-west-1"),
        ("rediss://porchlight-server:a-password@cache.example:6379", "eu-west-1"),
        ("rediss://porchlight-server@cache.example:6379", None),
    ],
    ids=["no user", "a password", "no region"],
)
def test_signing_in_with_aws_needs_a_user_no_password_and_a_region(url: str, region: str | None) -> None:
    with pytest.raises(ValueError, match="REDIS_URL"):
        connect(url, iam_cache="porchlight", region=region)
    with pytest.raises(ValueError, match="REDIS_IAM_CACHE"):
        Settings(
            mongodb_uri=SecretStr("mongodb://unused"),
            redis_url=SecretStr(url),
            redis_iam_cache="porchlight",
            aws_region=region,
        )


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


@pytest.mark.anyio
async def test_signing_in_with_aws_on_a_real_redis(
    monkeypatch: pytest.MonkeyPatch, real_redis: RedisCluster
) -> None:
    """As the server signs in, as a user with only the access AWS gives it
    (the bench makes porchlight-server so, compose.yaml): the cluster's
    own commands, a lease and news all go through. The bench takes any
    password, so the pass itself is the tests' above."""
    if await real_redis.acl_getuser("porchlight-server") is None:  # pyright: ignore[reportUnknownMemberType]
        pytest.skip("needs the bench's porchlight-server user (compose.yaml)")
    # Stand-in keys only: the AWS credentials on this machine stay out of it.
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    address = REDIS.replace("redis://", "redis://porchlight-server@", 1)
    signed_in = connect(address, iam_cache="porchlight-bench", region="eu-west-1")
    try:
        assert await signed_in.execute_command("ACL", "WHOAMI") == b"porchlight-server"  # pyright: ignore[reportUnknownMemberType]
        name = f"test-{secrets.token_hex(4)}"
        assert await Leases(signed_in).claim(name, lasting=timedelta(seconds=5)) is True
        assert await Leases(signed_in).claim(name, lasting=timedelta(seconds=5)) is False
        # Outside what it may touch: refused, not done.
        with pytest.raises(NoPermissionError):
            await signed_in.set("elsewhere", "x")
    finally:
        await signed_in.aclose()
