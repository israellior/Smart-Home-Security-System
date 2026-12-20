"""Requests to the server under test, as a particular caller.

On error bodies the tests check the status and the shape,
{"error": "..."}, but not the wording. The doorbell and the app act on the
status; the words are for people reading logs and can improve.
"""

from typing import Any, Protocol

import httpx

from harness import bench

_HTTP = httpx.Client(base_url=bench.BASE_URL, timeout=30.0)


class Caller(Protocol):
    """A doorbell or a person: anyone who sends an Authorization header."""

    @property
    def authorization(self) -> str: ...


class Api:
    """The API as one caller sees it. Keyword arguments go to httpx, such as json= or headers=."""

    def __init__(self, caller: Caller | None) -> None:
        self._headers = {"Authorization": caller.authorization} if caller else {}

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {**self._headers, **kwargs.pop("headers", {})}
        return _HTTP.request(method, path, headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)

    def options(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("OPTIONS", path, **kwargs)


def api(caller: Caller | None = None) -> Api:
    """Requests as this doorbell or person, or as nobody."""
    return Api(caller)


def expect(response: httpx.Response, status: int) -> Any:
    """The answer has this status. Returns its JSON body, or None when there is none."""
    assert response.status_code == status, f"expected {status}. {_describe(response)}"
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        raise AssertionError(f"the body is not JSON. {_describe(response)}") from None


def expect_error(response: httpx.Response, status: int) -> str:
    """The answer has this status and an {"error": "..."} body. Returns the error."""
    body = expect(response, status)
    error = body.get("error") if isinstance(body, dict) else None
    assert isinstance(error, str), f'expected {{"error": "..."}}. {_describe(response)}'
    assert error, f"the error is empty. {_describe(response)}"
    return error


def _describe(response: httpx.Response) -> str:
    """The request and the answer, never the request's headers, which hold credentials."""
    request = response.request
    return f"{request.method} {request.url.path} answered {response.status_code}: {response.text[:1000]}"
