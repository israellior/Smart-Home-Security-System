"""What every caller relies on before any route of its own: the health check
the load balancer and deploys use, the shape of "not found", and the
browser's permission for the app to call the API at all (CORS)."""

from harness import bench
from harness.api import api, expect, expect_error


def test_health_answers_without_signing_in():
    assert expect(api().get("/api/health"), 200)["ok"] is True


def test_an_unknown_path_is_404_with_an_error():
    expect_error(api().get("/api/no-such-thing"), 404)


def test_the_apps_origin_may_read_the_answers():
    answer = api().get("/api/health", headers={"Origin": bench.CLIENT_ORIGIN})

    expect(answer, 200)
    assert answer.headers.get("Access-Control-Allow-Origin") == bench.CLIENT_ORIGIN


def test_the_browsers_question_before_a_patch_with_a_token_gets_a_yes():
    """Before a PATCH or DELETE with a token, the browser asks first. Any 2xx
    is a yes to a browser: Node answers 204, other servers often 200."""
    answer = api().options(
        "/api/auth/me",
        headers={
            "Origin": bench.CLIENT_ORIGIN,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )

    assert 200 <= answer.status_code < 300
    assert answer.headers.get("Access-Control-Allow-Origin") == bench.CLIENT_ORIGIN
    methods = answer.headers.get("Access-Control-Allow-Methods", "").upper()
    assert "PATCH" in methods
    assert "DELETE" in methods
    assert "authorization" in answer.headers.get("Access-Control-Allow-Headers", "").lower()
