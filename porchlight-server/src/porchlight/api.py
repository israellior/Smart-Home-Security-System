"""The api part: HTTP for the app, the doorbells and the build machine, and
in time the browsers' socket (/signal). One FastAPI app, built from the
modules' routers."""

import uvicorn
from fastapi import FastAPI

from porchlight import accounts, doorbells, events, liveview, notifications, updates
from porchlight.shared import http
from porchlight.shared.settings import Settings, get_settings

MODULES = (accounts, doorbells, events, liveview, notifications, updates)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    # No /docs and no /openapi.json. Node publishes no description of its
    # API, so the server shows nothing beyond its routes.
    app = FastAPI(title="Porchlight", docs_url=None, redoc_url=None, openapi_url=None)
    http.install(app, client_origin=settings.client_origin)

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
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        server_header=False,
        # ECS kills a task 30 seconds after SIGTERM. Open requests get 20 of
        # those to finish, then the process exits on its own instead of being
        # killed in the middle of an answer.
        timeout_graceful_shutdown=20,
    )
