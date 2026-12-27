"""The body limit and the request log, which every route shares."""

import json
import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.types import Receive, Scope, Send

from porchlight.api import create_app
from porchlight.shared.http import SECURITY_HEADERS, TOO_LARGE
from porchlight.shared.logs import JsonFormatter, RequestLog
from porchlight.shared.settings import Settings

LIMIT = 100


def _app() -> FastAPI:
    app = create_app(Settings(mongodb_uri=SecretStr("mongodb://unused"), max_body_bytes=LIMIT))

    @app.post("/api/test/echo")
    async def echo(request: Request) -> dict[str, int]:
        return {"received": len(await request.body())}

    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_app())


def test_a_body_within_the_limit_is_read(client: TestClient) -> None:
    answer = client.post("/api/test/echo", content=b"x" * LIMIT)

    assert answer.status_code == 200
    assert answer.json() == {"received": LIMIT}


def test_a_body_that_says_it_is_too_large_is_refused_unread(client: TestClient) -> None:
    answer = client.post("/api/test/echo", content=b"x" * (LIMIT + 1))

    assert answer.status_code == 413
    assert answer.json() == {"error": TOO_LARGE}
    assert answer.headers["X-Content-Type-Options"] == SECURITY_HEADERS["X-Content-Type-Options"]


def test_a_body_that_doesnt_say_its_size_is_refused_once_it_passes_the_limit(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:
        yield b"x" * 60
        yield b"x" * 60

    answer = client.post("/api/test/echo", content=chunks())

    assert answer.status_code == 413
    assert answer.json() == {"error": TOO_LARGE}


def test_every_answer_carries_a_request_id(client: TestClient) -> None:
    first = client.get("/api/health").headers["X-Request-Id"]
    second = client.get("/api/health").headers["X-Request-Id"]

    assert first
    assert first != second


def test_the_load_balancers_trace_id_is_the_request_id(client: TestClient) -> None:
    trace = "Root=1-67891233-abcdef012345678912345678"

    answer = client.get("/api/health", headers={"X-Amzn-Trace-Id": trace})

    assert answer.headers["X-Request-Id"] == "1-67891233-abcdef012345678912345678"


def test_each_request_is_logged_once_as_json_with_its_id(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="porchlight.access")

    answer = client.get("/api/health?token=secret")

    [record] = [r for r in caplog.records if r.name == "porchlight.access"]
    line = json.loads(JsonFormatter().format(record))
    assert line["level"] == "INFO"
    assert line["method"] == "GET"
    assert line["path"] == "/api/health"
    assert line["status"] == 200
    assert "secret" not in json.dumps(line)
    assert answer.headers["X-Request-Id"]


ELB_CHECK = {"User-Agent": "ELB-HealthChecker/2.0"}


def _access_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "porchlight.access"]


def test_the_load_balancers_routine_health_checks_arent_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="porchlight.access")

    answer = client.get("/api/health", headers=ELB_CHECK)

    assert answer.status_code == 200
    assert answer.headers["X-Request-Id"]
    assert _access_records(caplog) == []


def test_the_load_balancers_other_requests_are_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="porchlight.access")

    answer = client.post("/api/test/echo", headers=ELB_CHECK, content=b"x")

    assert answer.status_code == 200
    [record] = _access_records(caplog)
    assert json.loads(JsonFormatter().format(record))["path"] == "/api/test/echo"


def test_a_failing_health_check_is_still_logged(caplog: pytest.LogCaptureFixture) -> None:
    async def unwell(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 503, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    caplog.set_level(logging.INFO, logger="porchlight.access")

    answer = TestClient(RequestLog(unwell)).get("/api/health", headers=ELB_CHECK)

    assert answer.status_code == 503
    [record] = _access_records(caplog)
    assert json.loads(JsonFormatter().format(record))["status"] == 503


# Paths, as Express matches them


@pytest.mark.parametrize(
    ("path", "status"), [("/api/health", 200), ("/api/health/", 200), ("/api/health//", 404)]
)
def test_one_slash_at_the_end_is_the_same_path_and_two_is_none(
    client: TestClient, path: str, status: int
) -> None:
    answer = client.get(path, follow_redirects=False)

    assert answer.status_code == status


def test_a_post_to_a_path_with_its_slash_reaches_the_route_without_a_redirect(client: TestClient) -> None:
    answer = client.post("/api/test/echo/", content=b"abc", follow_redirects=False)

    assert answer.status_code == 200
    assert answer.json() == {"received": 3}


def test_the_log_keeps_the_path_as_it_was_asked_for(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="porchlight.access")

    client.get("/api/health/?x=1")

    [record] = _access_records(caplog)
    assert json.loads(JsonFormatter().format(record))["path"] == "/api/health/"


def test_a_route_with_a_larger_limit_takes_its_own() -> None:
    app = create_app(
        Settings(mongodb_uri=SecretStr("mongodb://unused"), max_body_bytes=LIMIT),
    )

    # The api's own larger route (a face's photo) takes 200 KiB; a path
    # merely like it doesn't.
    @app.post("/api/devices/{device}/faces/{person}/photos/extra")
    async def not_the_photo_route(request: Request) -> dict[str, int]:
        return {"received": len(await request.body())}

    client = TestClient(app)

    assert client.post("/api/devices/d/faces/p/photos/extra", content=b"x" * (LIMIT + 1)).status_code == 413
