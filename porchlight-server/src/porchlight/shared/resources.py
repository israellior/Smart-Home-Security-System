"""What lives as long as the app does: the database connection, the HTTP
client for calls out, and the objects the modules build once on top of them.

The api opens them when it starts (its lifespan) and closes them when it
stops. Routes reach them through FastAPI dependencies, which tests can
override.
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast

import httpx2
from fastapi import Request
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.shared.settings import Settings

type Document = dict[str, Any]


@dataclass
class Resources:
    settings: Settings
    db: AsyncDatabase[Document]
    http: httpx2.AsyncClient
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
    settings: Settings, *, http_transport: httpx2.AsyncBaseTransport | None = None
) -> AsyncGenerator[Resources]:
    # tz_aware: dates come back in UTC with their zone, so they compare with
    # datetime.now(UTC). Connecting waits for the first query, so starting
    # without a reachable database is possible (and the health check works).
    mongo: AsyncMongoClient[Document] = AsyncMongoClient(
        settings.mongodb_uri.get_secret_value(), tz_aware=True, appname="porchlight-server"
    )
    # Every call out has a deadline. No redirects: a push service or Cognito
    # that redirects has nothing this server should follow.
    http = httpx2.AsyncClient(timeout=httpx2.Timeout(10.0), follow_redirects=False, transport=http_transport)
    try:
        yield Resources(settings=settings, db=mongo.get_default_database(), http=http)
    finally:
        await http.aclose()
        await mongo.close()


def resources(request: Request) -> Resources:
    """The running app's resources, for a FastAPI dependency."""
    return cast(Resources, request.app.state.resources)
