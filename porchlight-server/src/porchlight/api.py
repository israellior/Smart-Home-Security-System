"""The api part: HTTP for the app, the doorbells and the build machine, and
the browsers' socket (/signal). One FastAPI app, built from the modules'
routers.

This is the composition root: the one place that knows every module and
wires them to what they share (settings, the database, the HTTP client).
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx2
import uvicorn
from fastapi import FastAPI

from porchlight import (
    accounts,
    devicelink,
    doorbells,
    events,
    liveview,
    notifications,
    removals,
    screens,
    updates,
)
from porchlight.shared import http, logs
from porchlight.shared.doorbell_link import DoorbellLink
from porchlight.shared.limits import RateLimits
from porchlight.shared.redis import News, Orders
from porchlight.shared.resources import open_resources
from porchlight.shared.settings import Settings, get_settings

MODULES = (accounts, devicelink, doorbells, events, liveview, notifications, removals, screens, updates)

MAX_FRAME_BYTES = 64 * 1024
"""The largest frame the browsers' socket reads, as Node's: a hello with a
token is about a kilobyte, and there is no SDP on it. A larger one closes
the socket (1009) before it is buffered."""

PING_EVERY = 30.0
PONG_WITHIN = 60.0
"""A phone that loses its network doesn't close its socket; pings are what
clear it. Node let two go unanswered; a pong a minute late is the same."""

KEEP_ALIVE_SECONDS = 65
"""How long an idle connection is kept open: longer than the load balancer
keeps one (60 s, infra/terraform/loadbalancer.tf), as AWS advises. Shorter
(uvicorn's 5 s), and now and then the ALB sends a request down a connection
this end is closing, and the caller gets a 502."""


def create_app(
    settings: Settings | None = None,
    *,
    http_transport: httpx2.AsyncBaseTransport | None = None,
    news: News | None = None,
    orders: Orders | None = None,
    link: DoorbellLink | None = None,
) -> FastAPI:
    """`http_transport` stands in for the network on calls out, `news` and
    `orders` for Redis, and `link` for IoT Core, for tests."""
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        # Making the index waits for the database, so the port opens only
        # once it's reachable, as with Node.
        async with open_resources(
            settings, http_transport=http_transport, news=news, orders=orders, link=link
        ) as resources:
            await RateLimits(resources.db).prepare()
            await accounts.start(resources)
            await notifications.start(resources)
            await updates.start(resources)
            await events.start(resources)
            await doorbells.start(resources)
            await liveview.start(resources)
            await screens.start(resources)
            app.state.resources = resources
            yield

    # No /docs and no /openapi.json. Node publishes no description of its
    # API, so the server shows nothing beyond its routes.
    # No redirects between /path and /path/: http.py matches them as Express does.
    app = FastAPI(
        title="Porchlight",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        lifespan=lifespan,
    )
    doorbells.use_unread_counts(app, events.unread_counts)
    http.install(
        app,
        client_origin=settings.client_origin,
        max_body_bytes=settings.max_body_bytes,
        larger_bodies=doorbells.LARGER_BODIES,
    )

    @app.get("/api/health")
    async def health() -> dict[str, bool]:
        """For the load balancer and deploys. Answers as soon as the process can."""
        return {"ok": True}

    for module in MODULES:
        app.include_router(module.router)
    return app


def serve() -> None:
    """Runs the api until SIGTERM. Scaling means more copies, so each copy is
    one process."""
    settings = get_settings()
    logs.configure()
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        server_header=False,
        # Logging is set up above (JSON), and RequestLog writes the access
        # lines, each with its request's id.
        log_config=None,
        access_log=False,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
        ws_max_size=MAX_FRAME_BYTES,
        ws_ping_interval=PING_EVERY,
        ws_ping_timeout=PONG_WITHIN,
        # A frame is a kilobyte of JSON: compressing it costs more than it saves.
        ws_per_message_deflate=False,
        # ECS kills a task 30 seconds after SIGTERM. Open requests get 20 of
        # those to finish, then the process exits on its own instead of being
        # killed in the middle of an answer.
        timeout_graceful_shutdown=20,
    )
