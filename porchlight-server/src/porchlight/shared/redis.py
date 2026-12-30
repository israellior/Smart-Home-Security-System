"""What the copies share through Redis: live news for the browsers' sockets,
orders for whoever holds them, and leases, so that one copy does a job meant
to be done once.

Redis is ElastiCache Serverless for Valkey in AWS, and a one-node cluster on
the bench (contract-tests/bench). Serverless is a cluster behind a single
address, so the client is a cluster client in both places. In AWS it signs
in with the task role, as the database does (AwsPass): no password exists.

Both are best-effort, and neither can fail a request. News that can't be
published is logged and dropped: a browser has what it missed the next time
it loads the page or reconnects, as when a server restarts. A lease that
can't be asked for is granted, because the only jobs behind one are those
that are harmless to run twice (the hourly clean-up); the lease saves the
work, it doesn't make it safe.

What the copies keep there between them (the live calls, the turns) is
state.py's, and isn't best-effort.
"""

import asyncio
import json
import logging
import math
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol, cast
from urllib.parse import unquote, urlsplit, urlunsplit

import boto3
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials, ReadOnlyCredentials
from botocore.exceptions import BotoCoreError
from bson import ObjectId
from redis.asyncio.cluster import RedisCluster
from redis.credentials import CredentialProvider
from redis.exceptions import AuthenticationError, RedisClusterException, RedisError

log = logging.getLogger(__name__)

NEWS_CHANNEL = "porchlight:browsers"
"""Where live news is published, as `{"doorbell": "<id>", "frame": {...}}`.
Every copy listens, and passes it to its screens (the screens package); so
does Node, until it stops, for the screens still on it (src/signaling/news.js)."""

ORDERS_CHANNEL = "porchlight:orders"
"""Where orders are published, as `{"order": "<name>", ...}`. Every copy
carries out those for its screens, as Node does for its own until it stops
(src/signaling/orders.js)."""

MAX_MESSAGE_BYTES = 64 * 1024
"""The largest news or order a listener takes, as Node's: the largest real
one, an event with its visitor's name, is a few kilobytes."""

LEASE_PREFIX = "porchlight:lease:"

TIMEOUT_SECONDS = 2.0
"""The longest a request waits on Redis. It answers in about a millisecond;
anything slower is a fault, and the request goes on without it."""

FAILURES = (RedisError, RedisClusterException, OSError, TimeoutError)
"""What a call to Redis raises when it can't be reached or answer. Anything
else is a bug here, and is left to fail loudly."""


PASS_SECONDS = 15 * 60
"""How long a pass is good for: ElastiCache's longest."""


def aws_pass(*, user: str, cache: str, region: str, credentials: ReadOnlyCredentials) -> str:
    """A pass into ElastiCache Serverless `cache` as `user`, the password IAM
    authentication takes: a request to connect, presigned with AWS's
    Signature Version 4 for the elasticache service, without its scheme.
    Node makes the same (src/signaling/awsPass.js), and both tests hold one
    pass, so the two stay the same."""
    request = AWSRequest(
        method="GET",
        # The cache's name is the host, lower case, as ElastiCache checks it.
        url=f"http://{cache.lower()}/",
        params={"Action": "connect", "User": user, "ResourceType": "ServerlessCache"},
    )
    SigV4QueryAuth(credentials, "elasticache", region, expires=PASS_SECONDS).add_auth(request)
    # The stubs allow a request without a URL; this one was made with one.
    return cast(str, request.url).removeprefix("http://")


class AwsPass(CredentialProvider):
    """Redis's sign-in with this server's AWS role, as it signs in to the
    database: ElastiCache's IAM authentication, behind redis-py's
    credentials Strategy (GoF). Every new connection shows a pass made then,
    signed with the role's credentials, which the SDK renews; nothing is
    stored. ElastiCache ends such a connection after 12 hours, and the
    client's next one signs in afresh.

    `credentials` stand in for the task role's, for tests."""

    def __init__(self, *, user: str, cache: str, region: str, credentials: Credentials | None = None) -> None:
        self._user, self._cache, self._region = user, cache, region
        self._credentials = credentials

    def get_credentials(self) -> tuple[str, str]:
        try:
            if self._credentials is None:
                self._credentials = boto3.Session().get_credentials()
            if self._credentials is None:
                raise AuthenticationError("No AWS credentials to sign in to Redis with")
            frozen = self._credentials.get_frozen_credentials()
        except BotoCoreError as error:
            # A failure of Redis's, as far as the callers are concerned:
            # best-effort, like Redis being down (see the module's docstring).
            raise AuthenticationError(f"No AWS credentials to sign in to Redis with: {error}") from error
        return self._user, aws_pass(
            user=self._user, cache=self._cache, region=self._region, credentials=frozen
        )

    async def get_credentials_async(self) -> tuple[str, str]:
        # Signing is arithmetic, but renewing the role's credentials is a
        # call over the network, so it runs off the event loop.
        return await asyncio.to_thread(self.get_credentials)


def connect(url: str, *, iam_cache: str | None = None, region: str | None = None) -> RedisCluster:
    """The client. It connects on its first command, not now, so the server
    starts (and answers its health check) while Redis can't be reached.

    With `iam_cache` it signs in as the URL's user with the task role
    (AwsPass), and the URL names the user without a password."""
    sign_in: AwsPass | None = None
    if iam_cache is not None:
        parts = urlsplit(url)
        if not parts.username or parts.password is not None or not region:
            raise ValueError(
                "Signing in to Redis with AWS takes a user in REDIS_URL, no password, and a region"
            )
        sign_in = AwsPass(user=unquote(parts.username), cache=iam_cache, region=region)
        # redis-py takes a user from the URL or a sign-in, not both.
        url = urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
    return RedisCluster.from_url(
        url,
        socket_timeout=TIMEOUT_SECONDS,
        socket_connect_timeout=TIMEOUT_SECONDS,
        # Ours, not the redis library's default name, in CLIENT LIST.
        client_name="porchlight-server",
        credential_provider=sign_in,
    )


class News(Protocol):
    """Live news for everyone with a doorbell open: the Observer pattern
    (GoF) across processes. A module says what happened; whichever copy
    holds those browsers' sockets passes it on (and Node, for its own, until
    it stops). The modules see this call, not Redis, so the tests listen in
    memory."""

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
        except FAILURES as error:
            log.warning("Live news for %s not published (%s): %s", doorbell, frame.get("type"), error)


class LocalNews:
    """Without Redis: one copy, whose screens are told at once (the Hub)."""

    def __init__(self, hub: Hub) -> None:
        self._hub = hub

    async def tell(self, doorbell: ObjectId, frame: Mapping[str, object]) -> None:
        await self._hub.news(str(doorbell), dict(frame))


@dataclass(frozen=True)
class EndMember:
    """Someone removed from a doorbell, or leaving it: their sockets on it
    close for good, and their viewer sessions end (Node's disconnectMember)."""

    doorbell: ObjectId
    user: ObjectId


@dataclass(frozen=True)
class EndUser:
    """Everything a person has open closes for good: signed out everywhere,
    or the account deleted (Node's disconnectUser). Without a reason Node
    says "Signed out"."""

    user: ObjectId
    reason: str | None = None


@dataclass(frozen=True)
class ForgetDoorbell:
    """A doorbell deleted: its live calls and its signal strength go, with
    nobody told (there is no doorbell left to tell)."""

    doorbell: ObjectId


@dataclass(frozen=True)
class DoorbellPresence:
    """A doorbell came online or went away, as IoT Core's connect and
    disconnect events say once the database agrees it changed (module 8):
    the screens told, its last signal reading dropped, and on a disconnect
    the talk button let go (Node's deviceConnected, deviceDisconnected)."""

    doorbell: ObjectId
    connected: bool


@dataclass(frozen=True)
class LinkReading:
    """A doorbell's Wi-Fi signal (module 8): Node keeps the latest for a
    screen that opens later, and passes it to those open now (handleLink).
    `rssi` in dBm, -120 to 0, or None; `ssid` at most 32 bytes, or None."""

    doorbell: ObjectId
    rssi: float | None
    ssid: str | None


@dataclass(frozen=True)
class CallStatus:
    """A doorbell's live call, as it reports it (module 8): `live`, `down`
    or `ended`, for the viewer sessions Node holds (handleCallStatus)."""

    doorbell: ObjectId
    state: str
    session: str | None


type Order = EndMember | EndUser | ForgetDoorbell | DoorbellPresence | LinkReading | CallStatus
"""What only the holder of a screen can do, asked of it. Each is a Command
(GoF): a name and its fields, carried to every copy. The first three are
carried out by the copies (the screens package) and by Node; the last three
by Node alone, for its screens and calls until it stops (module 8): the
copies keep those in Redis themselves (module 9)."""


def order_message(order: Order) -> dict[str, object]:
    """An order as it goes on the channel (Node's orders.js reads it). Every
    field is sent, with null where there is nothing: Node checks each."""
    match order:
        case EndMember(doorbell=doorbell, user=user):
            return {"order": "end-member", "doorbell": str(doorbell), "user": str(user)}
        case EndUser(user=user, reason=reason):
            message: dict[str, object] = {"order": "end-user", "user": str(user)}
            if reason is not None:
                message["reason"] = reason
            return message
        case ForgetDoorbell(doorbell=doorbell):
            return {"order": "forget-doorbell", "doorbell": str(doorbell)}
        case DoorbellPresence(doorbell=doorbell, connected=connected):
            return {"order": "doorbell-presence", "doorbell": str(doorbell), "connected": connected}
        case LinkReading(doorbell=doorbell, rssi=rssi, ssid=ssid):
            # A whole number of dBm is sent as one: -61, not -61.0.
            sent = int(rssi) if rssi is not None and math.isfinite(rssi) and rssi == int(rssi) else rssi
            return {"order": "link", "doorbell": str(doorbell), "rssi": sent, "ssid": ssid}
        case CallStatus(doorbell=doorbell, state=state, session=session):
            return {"order": "call-status", "doorbell": str(doorbell), "state": state, "session": session}


class Orders(Protocol):
    """Orders for whoever holds the browsers' sockets and the live calls. An
    Adapter, as News is: the modules give an order, not a Redis command, and
    the tests hear them in memory."""

    async def give(self, order: Order) -> None:
        """Sends the order to every copy that holds sockets. Never raises."""
        ...


class RedisOrders:
    def __init__(self, redis: RedisCluster) -> None:
        self._redis = redis

    async def give(self, order: Order) -> None:
        message = order_message(order)
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                await self._redis.spublish(ORDERS_CHANNEL, json.dumps(message, separators=(",", ":")))
        except FAILURES as error:
            log.warning("Order %s not published: %s", message["order"], error)


class LocalOrders:
    """Without Redis: one copy, which carries them out at once (the Hub)."""

    def __init__(self, hub: Hub) -> None:
        self._hub = hub

    async def give(self, order: Order) -> None:
        await self._hub.order(order)


_ID = re.compile(r"[0-9a-f]{24}")
MAX_REASON_BYTES = 123
"""The longest reason a WebSocket close frame can carry."""
_NO_REASON = object()


def _id(value: object) -> ObjectId | None:
    return ObjectId(value) if isinstance(value, str) and _ID.fullmatch(value) else None


def read_news(message: str | bytes) -> tuple[str, dict[str, object]] | None:
    """The doorbell and the frame in a message on the news channel, or None
    for one that isn't news (logged), as Node's news.js reads it."""
    if len(message) > MAX_MESSAGE_BYTES:
        log.warning("Live news: a message over 64 KiB, dropped")
        return None
    try:
        news = json.loads(message)
    except ValueError:
        log.warning("Live news: a message that is not JSON, dropped")
        return None
    body = cast(dict[str, object], news) if isinstance(news, dict) else {}
    doorbell, frame = body.get("doorbell"), body.get("frame")
    shown = cast(dict[str, object], frame) if isinstance(frame, dict) else None
    if not isinstance(doorbell, str) or shown is None or not isinstance(shown.get("type"), str):
        log.warning("Live news: a message without a doorbell and a frame, dropped")
        return None
    return doorbell, shown


def read_order(message: str | bytes) -> Order | None:
    """The order in a message on the orders channel, checked as Node's
    orders.js checks it, or None (logged). Only the orders the copies carry
    out: the three for Node alone are left to it, without a word."""
    if len(message) > MAX_MESSAGE_BYTES:
        log.warning("Orders: a message over 64 KiB, dropped")
        return None
    try:
        given = json.loads(message)
    except ValueError:
        log.warning("Orders: not JSON, dropped")
        return None
    if not isinstance(given, dict):
        log.warning("Orders: not an object, dropped")
        return None
    fields = cast(dict[str, object], given)
    name = fields.get("order")
    if name in NODES_ORDERS:
        return None
    doorbell, user = _id(fields.get("doorbell")), _id(fields.get("user"))
    match name:
        case "end-member" if doorbell is not None and user is not None:
            return EndMember(doorbell=doorbell, user=user)
        case "end-user" if user is not None:
            # Left out is no reason; null is not one, as Node reads it.
            reason = fields.get("reason", _NO_REASON)
            if reason is _NO_REASON:
                return EndUser(user=user)
            if isinstance(reason, str) and reason and len(reason.encode()) <= MAX_REASON_BYTES:
                return EndUser(user=user, reason=reason)
        case "forget-doorbell" if doorbell is not None:
            return ForgetDoorbell(doorbell=doorbell)
        case _:
            pass
    log.warning("Orders: %r that is not one, dropped", name if isinstance(name, str) else type(name).__name__)
    return None


NODES_ORDERS = frozenset({"doorbell-presence", "link", "call-status"})
"""For Node's screens and calls (module 8), which the copies keep in Redis themselves."""


type NewsListener = Callable[[str, dict[str, object]], Awaitable[None]]
type OrderListener = Callable[[Order], Awaitable[None]]


class Hub:
    """Where news and orders reach this copy's screens: the Observer (GoF)
    inside one process. The screens package listens here. They arrive from
    Redis (its listener), or, with one copy and no Redis, straight from the
    module that tells (LocalNews, LocalOrders). A listener that fails is
    logged and the others still hear it."""

    def __init__(self) -> None:
        self._news: list[NewsListener] = []
        self._orders: list[OrderListener] = []

    def listen(self, *, news: NewsListener, orders: OrderListener) -> None:
        self._news.append(news)
        self._orders.append(orders)

    async def news(self, doorbell: str, frame: dict[str, object]) -> None:
        for listener in self._news:
            try:
                await listener(doorbell, frame)
            except Exception:  # a bug in one listener mustn't stop the rest
                log.exception("Live news for %s failed", doorbell)

    async def order(self, order: Order) -> None:
        for listener in self._orders:
            try:
                await listener(order)
            except Exception:  # as above
                log.exception("Order %s failed", type(order).__name__)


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
        except FAILURES as error:
            log.warning("Could not ask Redis for the %s lease, so doing it anyway: %s", name, error)
            return True
        return bool(taken)
