"""What every answer from the api shares, before any module has a route: the
health check, the error shape, the security headers and CORS.

contract-tests/tests/test_api_basics.py checks the same things over HTTP,
against Node or this server. These run in-process, without a server."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, SecretStr

from porchlight.api import create_app
from porchlight.shared.http import SECURITY_HEADERS, UNEXPECTED
from porchlight.shared.settings import Settings

APP_ORIGIN = "https://app.example"


class Thing(BaseModel):
    name: str


def _app() -> FastAPI:
    """The api, plus two routes that only tests have: one that fails and one with a body."""
    app = create_app(Settings(mongodb_uri=SecretStr("mongodb://unused"), client_origin=APP_ORIGIN))

    @app.get("/api/test/fails")
    async def fails() -> None:
        raise RuntimeError("the database is down")

    @app.post("/api/test/things")
    async def things(thing: Thing) -> Thing:
        return thing

    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_app())


def test_health_answers_ok(client: TestClient) -> None:
    answer = client.get("/api/health")

    assert answer.status_code == 200
    assert answer.json() == {"ok": True}


def test_an_unknown_path_is_404_with_an_error(client: TestClient) -> None:
    answer = client.get("/api/no-such-thing")

    assert answer.status_code == 404
    assert answer.json() == {"error": "Not Found"}


def test_no_description_of_the_api_is_published(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_an_unexpected_error_is_a_500_that_says_nothing_and_is_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    answer = client.get("/api/test/fails", headers={"Origin": APP_ORIGIN})

    assert answer.status_code == 500
    assert answer.json() == {"error": UNEXPECTED}
    assert "the database is down" not in answer.text
    # Readable by the app, so it can say what happened.
    assert answer.headers["Access-Control-Allow-Origin"] == APP_ORIGIN
    assert "GET /api/test/fails" in caplog.text
    assert "the database is down" in caplog.text


def test_a_body_of_the_wrong_shape_is_a_400_naming_the_problem(client: TestClient) -> None:
    answer = client.post("/api/test/things", json={"colour": "red"})

    assert answer.status_code == 400
    error = answer.json()["error"]
    assert "name" in error


def test_a_body_that_is_not_json_is_a_400(client: TestClient) -> None:
    answer = client.post(
        "/api/test/things", content=b"{not json", headers={"Content-Type": "application/json"}
    )

    assert answer.status_code == 400
    assert answer.json()["error"]


@pytest.mark.parametrize("path", ["/api/health", "/api/no-such-thing", "/api/test/fails"])
def test_every_answer_has_the_security_headers(client: TestClient, path: str) -> None:
    answer = client.get(path)

    for name, value in SECURITY_HEADERS.items():
        assert answer.headers[name] == value


def test_the_apps_origin_may_read_the_answers(client: TestClient) -> None:
    answer = client.get("/api/health", headers={"Origin": APP_ORIGIN})

    assert answer.headers["Access-Control-Allow-Origin"] == APP_ORIGIN


def test_another_origin_may_not(client: TestClient) -> None:
    answer = client.get("/api/health", headers={"Origin": "https://elsewhere.example"})

    assert answer.status_code == 200
    assert "Access-Control-Allow-Origin" not in answer.headers


def test_the_browsers_question_before_a_patch_with_a_token_gets_a_yes(client: TestClient) -> None:
    answer = client.options(
        "/api/auth/me",
        headers={
            "Origin": APP_ORIGIN,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )

    assert answer.status_code == 200
    assert answer.headers["Access-Control-Allow-Origin"] == APP_ORIGIN
    assert "PATCH" in answer.headers["Access-Control-Allow-Methods"]
    assert "DELETE" in answer.headers["Access-Control-Allow-Methods"]
    assert "authorization" in answer.headers["Access-Control-Allow-Headers"].lower()


def test_a_header_the_app_never_sends_is_refused(client: TestClient) -> None:
    answer = client.options(
        "/api/auth/me",
        headers={
            "Origin": APP_ORIGIN,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "x-something-else",
        },
    )

    assert answer.status_code == 400
