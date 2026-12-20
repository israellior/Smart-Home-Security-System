"""The body limit and the request log, which every route shares."""

import json
import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from porchlight.api import create_app
from porchlight.shared.http import SECURITY_HEADERS, TOO_LARGE
from porchlight.shared.logs import JsonFormatter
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
