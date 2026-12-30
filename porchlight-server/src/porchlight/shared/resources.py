"""What lives as long as the app does: the database connection, the HTTP
client for calls out, Redis (live news, orders, leases and what the copies
keep between them), the link to the doorbells, the background work, and the
objects the modules build once on top of them.

The api opens them when it starts (its lifespan) and closes them when it
stops. Routes reach them through FastAPI dependencies, which tests can
override.
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, cast

import httpx2
from fastapi import Request
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio.cluster import RedisCluster

from porchlight.shared import redis
from porchlight.shared.background import Background
from porchlight.shared.doorbell_link import DoorbellLink, iot_core_link
from porchlight.shared.redis import Hub, Leases, LocalNews, LocalOrders, News, Orders, RedisNews, RedisOrders
from porchlight.shared.settings import Settings
from porchlight.shared.state import MemoryState, RedisState, State

type Document = dict[str, Any]


@dataclass
class Resources:
    settings: Settings
    db: AsyncDatabase[Document]
    http: httpx2.AsyncClient
    news: News
    """Live news for the browsers' sockets (redis.py)."""
    orders: Orders
    """Orders for whoever holds those sockets and the live calls (redis.py)."""
    link: DoorbellLink
    """What the server says to a doorbell (doorbell_link.py)."""
    leases: Leases
    background: Background
    state: State
    """What the copies keep between them: the live calls, the turns (state.py)."""
    hub: Hub
    """Where news and orders reach this copy's screens (redis.py)."""
    redis: RedisCluster | None
    """The copies' Redis, for listening on it (the screens package); None without one."""
    _made: dict[Callable[..., Any], Any] = field(default_factory=dict[Callable[..., Any], Any])

    def per_app[T](self, make: Callable[[Resources], T]) -> T:
        """One `make(resources)` for this app, made on first use and kept.

        A Singleton, but one per running app rather than per process: a
        module-level object would outlive the app that made it and leak from
        one test into the next. Made without waiting on anything, so two
        requests can't both make one."""
        if make not in self._made:
            self._made[make] = make(self)
        return cast(T, self._made[make])


@asynccontextmanager
async def open_resources(
    settings: Settings,
    *,
    http_transport: httpx2.AsyncBaseTransport | None = None,
    news: News | None = None,
    orders: Orders | None = None,
    link: DoorbellLink | None = None,
    state: State | None = None,
) -> AsyncGenerator[Resources]:
    """`http_transport`, `news`, `orders`, `link` and `state` stand in for the
    network, Redis and IoT Core, for tests."""
    # tz_aware: dates come back in UTC with their zone, so they compare with
    # datetime.now(UTC). Connecting waits for the first query, so starting
    # without a reachable database is possible (and the health check works).
    mongo: AsyncMongoClient[Document] = AsyncMongoClient(
        settings.mongodb_uri.get_secret_value(), tz_aware=True, appname="porchlight-server"
    )
    # Every call out has a deadline. No redirects: a push service or Cognito
    # that redirects has nothing this server should follow.
    http = httpx2.AsyncClient(timeout=httpx2.Timeout(10.0), follow_redirects=False, transport=http_transport)
    shared = (
        redis.connect(
            settings.redis_url.get_secret_value(),
            iam_cache=settings.redis_iam_cache,
            region=settings.aws_region,
        )
        if settings.redis_url
        else None
    )
    hub = Hub()
    if news is None:
        news = RedisNews(shared) if shared is not None else LocalNews(hub)
    if orders is None:
        orders = RedisOrders(shared) if shared is not None else LocalOrders(hub)
    if link is None:
        link = iot_core_link(settings)
    background = Background()
    try:
        yield Resources(
            settings=settings,
            db=mongo.get_default_database(),
            http=http,
            news=news,
            orders=orders,
            link=link,
            leases=Leases(shared),
            background=background,
            state=state if state is not None else RedisState(shared) if shared is not None else MemoryState(),
            hub=hub,
            redis=shared,
        )
    finally:
        # Pushes still going out get a few of the seconds ECS allows after
        # SIGTERM; they need the database and the HTTP client, so first.
        await background.stop(grace=timedelta(seconds=5))
        if shared is not None:
            await shared.aclose()
        await http.aclose()
        await mongo.close()


def resources(request: Request) -> Resources:
    """The running app's resources, for a FastAPI dependency."""
    return cast(Resources, request.app.state.resources)
