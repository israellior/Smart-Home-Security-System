"""Logs as one JSON object per line, which CloudWatch Logs can search by field.

Every line written while a request is being answered carries that request's
id: the load balancer's trace id when there is one (X-Amzn-Trace-Id), so a
line here can be found beside the load balancer's own record of the
request. The id goes back to the caller as X-Request-Id.
"""

import json
import logging
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

access = logging.getLogger("porchlight.access")

QUIETED = ("httpx2", "httpcore2")
"""The HTTP client's loggers. httpx2 logs every request it makes with the
full URL, and for web push that URL is the subscription's endpoint, which
names one browser; such addresses stay out of the log. Their warnings still
come through."""


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = _request_id.get()
        if request_id:
            line["request_id"] = request_id
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            line.update(fields)  # pyright: ignore[reportUnknownArgumentType]
        if record.exc_info:
            line["error"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


def configure(level: int = logging.INFO) -> None:
    """Sends every logger, Uvicorn's included, to stdout as JSON, the HTTP
    client's at warnings and above (QUIETED)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).propagate = True
    for name in QUIETED:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


def _routine_health_check(scope: Scope, headers: dict[bytes, bytes], status: int) -> bool:
    """The load balancer asks every 15 seconds from each zone, which would
    be most of the log. As Caddy's log_skip did in front of Node, those
    lines go; unlike there, one that fails is still logged."""
    return (
        status == 200
        and scope["path"] == "/api/health"
        and headers.get(b"user-agent", b"").startswith(b"ELB-HealthChecker/")
    )


class RequestLog:
    """Gives each request its id, and logs one line when it has been answered,
    except for the load balancer's routine health checks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        trace = headers.get(b"x-amzn-trace-id", b"").decode("latin-1")
        request_id = trace.removeprefix("Root=").split(";")[0] if trace else uuid.uuid4().hex
        token = _request_id.set(request_id)
        started = time.perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-Id"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            if not _routine_health_check(scope, headers, status):
                # The path only: a query string can hold something private.
                access.info(
                    "%s %s %s",
                    scope["method"],
                    scope["path"],
                    status,
                    extra={
                        "fields": {
                            "method": scope["method"],
                            "path": scope["path"],
                            "status": status,
                            "ms": round((time.perf_counter() - started) * 1000, 1),
                        }
                    },
                )
            _request_id.reset(token)
