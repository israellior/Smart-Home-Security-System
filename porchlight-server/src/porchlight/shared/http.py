"""What every HTTP answer shares, whichever module gives it.

- Errors are {"error": "..."}, the shape Node gives and the app reads.
- The security headers that Caddy adds in front of Node today. A load
  balancer adds none, so the server adds them itself.
- CORS: the app's origin may call the API, as Node's cors() allows.
"""

import logging
from typing import cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

# The API only ever answers with JSON, so a browser has no reason to render,
# frame or run anything from it. The CSP says exactly that.
SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

UNEXPECTED = "Something went wrong on the server"
"""Node's words for a 500, which never say what went wrong."""


def install(app: FastAPI, *, client_origin: str) -> None:
    """Gives the app the shared error shape, headers and CORS."""
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)

    # The last middleware added runs first, so a request passes through CORS,
    # then the security headers, then the 500 catcher, and then the route.
    app.add_middleware(_UnexpectedErrors)
    app.add_middleware(_SecurityHeaders)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[client_origin],
        # Node's cors() allows these methods by default.
        allow_methods=["GET", "HEAD", "PUT", "PATCH", "POST", "DELETE"],
        # The only headers the app sends (src/api/client.js).
        allow_headers=["Authorization", "Content-Type"],
    )


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    """Every HTTPException, the router's 404 and 405 among them, as {"error": detail}."""
    error = cast(HTTPException, exc)
    return JSONResponse({"error": error.detail}, status_code=error.status_code, headers=error.headers)


async def _invalid_request(request: Request, exc: Exception) -> JSONResponse:
    """A request that doesn't fit the route's shape (bad JSON included) is a 400,
    as in Node, not FastAPI's 422. The first problem is enough to fix it."""
    errors = cast(RequestValidationError, exc).errors()
    if not errors:
        return JSONResponse({"error": "Invalid request"}, status_code=400)
    first = errors[0]
    where = ".".join(str(part) for part in first.get("loc", ()))
    message = str(first.get("msg", "Invalid request"))
    return JSONResponse({"error": f"{where}: {message}" if where else message}, status_code=400)


class _SecurityHeaders:
    """Adds SECURITY_HEADERS to every HTTP answer that hasn't set its own."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _UnexpectedErrors:
    """Turns an error that nothing handled into Node's 500, {"error": UNEXPECTED}.

    It sits inside the CORS layer so the browser can read the answer.
    Starlette's own last resort sits outside every middleware: its 500 would
    reach the browser without the CORS header, and the app would see only a
    failed request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        answering = False

        async def watching_send(message: Message) -> None:
            nonlocal answering
            if message["type"] == "http.response.start":
                answering = True
            await send(message)

        try:
            await self.app(scope, receive, watching_send)
        except Exception:
            # Once the status line has gone it's too late for a 500. Uvicorn
            # closes the connection, which is all that can be done.
            if answering:
                raise
            # The path only: a query string can hold something private.
            log.exception("Unexpected error on %s %s", scope["method"], scope["path"])
            await JSONResponse({"error": UNEXPECTED}, status_code=500)(scope, receive, send)
