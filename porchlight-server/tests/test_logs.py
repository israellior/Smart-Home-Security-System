"""What the server's log setup lets through: everything as JSON on stdout,
except what shouldn't be kept."""

import asyncio
import json
import logging
from collections.abc import Iterator

import httpx2
import pytest

from porchlight.shared.logs import JsonFormatter, configure

ENDPOINT = "https://web.push.apple.com/one-browsers-subscription"


@pytest.fixture
def configured() -> Iterator[None]:
    """configure() changes logging for the whole process; this puts it back."""
    root = logging.getLogger()
    root_level = root.level
    names = ("httpx2", "httpcore2", "uvicorn", "uvicorn.error")
    saved = {name: logging.getLogger(name) for name in names}
    before = {name: (log.level, log.handlers[:], log.propagate) for name, log in saved.items()}
    yield
    for handler in root.handlers[:]:
        if isinstance(handler.formatter, JsonFormatter):
            root.removeHandler(handler)
    root.setLevel(root_level)
    for name, (level, handlers, propagate) in before.items():
        saved[name].setLevel(level)
        saved[name].handlers[:] = handlers
        saved[name].propagate = propagate


async def _push_through_the_client() -> None:
    transport = httpx2.MockTransport(lambda request: httpx2.Response(201))
    async with httpx2.AsyncClient(transport=transport) as http:
        await http.post(ENDPOINT, content=b"sealed")


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_a_push_services_address_stays_out_of_the_log(
    configured: None, capsys: pytest.CaptureFixture[str], level: int
) -> None:
    configure(level)

    asyncio.run(_push_through_the_client())
    logging.getLogger("porchlight.test").info("our own lines still come through")

    out = capsys.readouterr().out
    assert "one-browsers-subscription" not in out
    # At DEBUG there are others' lines too (asyncio names its event loop).
    lines = [json.loads(text) for text in out.splitlines()]
    assert not [line for line in lines if line["logger"].startswith(("httpx2", "httpcore2"))]
    assert "our own lines still come through" in [line["message"] for line in lines]


def test_the_http_clients_warnings_still_come_through(
    configured: None, capsys: pytest.CaptureFixture[str]
) -> None:
    configure()

    logging.getLogger("httpx2").warning("something worth knowing")

    [line] = [json.loads(text) for text in capsys.readouterr().out.splitlines()]
    assert line["logger"] == "httpx2"
    assert line["level"] == "WARNING"
