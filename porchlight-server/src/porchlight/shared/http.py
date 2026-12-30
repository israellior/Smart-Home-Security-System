"""What every HTTP answer shares, whichever module gives it.

- Errors are {"error": "..."}, the shape Node gives and the app reads.
- The security headers that Caddy adds in front of Node today. A load
  balancer adds none, so the server adds them itself.
- CORS: the app's origin may call the API, as Node's cors() allows.
- A limit on the size of a request's body, as Node's express.json() has,
  and a larger one where a route takes more (a face's photo).
- Paths matched as Express matches them: one slash at the end is allowed.
- A log line for every request, with an id (logs.py).

The middleware is a Chain of Responsibility (GoF): each link either
answers a request itself (CORS answers the browser's preflight question,
the body limit answers 413) or passes it on to the next.
"""

import logging
import re
from collections.abc import Mapping
from typing import cast

from fastapi import FastAPI, Request
from fastapi import HTTPException as FastApiHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from porchlight.shared.logs import RequestLog
from porchlight.shared.state import StateUnavailable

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

TOO_LARGE = "That request is too large"

BUSY = "The server is busy. Try again in a moment."
"""What the copies keep between them (state.py) couldn't be reached: a
moment's trouble, said as one, not a 500."""


def install(
    app: FastAPI, *, client_origin: str, max_body_bytes: int, larger_bodies: Mapping[str, int] | None = None
) -> None:
    """Gives the app the shared error shape, headers, CORS, body limit and
    request log. `larger_bodies` maps a path (a regular expression matched
    whole, a slash at the end allowed) to its own limit."""
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_exception_handler(StateUnavailable, _busy)

    # The last middleware added runs first. So a request passes through the
    # log, CORS, the security headers, the 500 catcher, the body limit and
    # the path's last slash, and then reaches the route.
    app.add_middleware(_ExpressPaths)
    app.add_middleware(
        _BodyLimit,
        max_bytes=max_body_bytes,
        larger=[(re.compile(f"{path}/?"), limit) for path, limit in (larger_bodies or {}).items()],
    )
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
    app.add_middleware(RequestLog)


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    """Every HTTPException, the router's 404 and 405 among them, as {"error": detail}."""
    error = cast(HTTPException, exc)
    return JSONResponse({"error": error.detail}, status_code=error.status_code, headers=error.headers)


async def _busy(request: Request, exc: Exception) -> JSONResponse:
    log.warning("%s %s: %s", request.method, request.url.path, exc)
    return JSONResponse({"error": BUSY}, status_code=503)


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


class _ExpressPaths:
    """Express's routing isn't strict: /api/push/key/ is /api/push/key, though
    /api/push/key// is nothing. So one slash at the end comes off before the
    routes are matched, and the route answers, where Starlette would answer
    with a redirect (a doorbell that POSTs doesn't follow one). Last in the
    chain, so the log keeps the path as it was asked for."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path", "")
        if scope["type"] == "http" and len(path) > 1 and path.endswith("/") and not path.endswith("//"):
            scope = {**scope, "path": path[:-1]}
            raw_path = scope.get("raw_path")
            if isinstance(raw_path, bytes) and raw_path.endswith(b"/"):
                scope["raw_path"] = raw_path[:-1]
        await self.app(scope, receive, send)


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


class _BodyLimit:
    """Refuses a body over `max_bytes` with a 413, before it is all read.

    A body that says its size (Content-Length) is refused without reading
    any of it. One that doesn't is counted as it arrives, and refused as soon
    as it passes the limit: the route asks for the body, and the HTTPException
    raised here reaches the shared error handler. Neither Uvicorn nor a load
    balancer limits a body's size, so without this a client could send
    gigabytes."""

    def __init__(
        self, app: ASGIApp, *, max_bytes: int, larger: list[tuple[re.Pattern[str], int]] | None = None
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.larger = larger or []

    def limit_for(self, path: str) -> int:
        """The route's own limit, if it has one; the general one otherwise."""
        return next((limit for pattern, limit in self.larger if pattern.fullmatch(path)), self.max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        max_bytes = self.limit_for(scope.get("path", ""))
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > max_bytes:
            await JSONResponse({"error": TOO_LARGE}, status_code=413)(scope, receive, send)
            return

        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > max_bytes:
                    raise FastApiHTTPException(status_code=413, detail=TOO_LARGE)
            return message

        await self.app(scope, counting_receive, send)
