"""Fixtures every test file can ask for: a doorbell, browsers' sockets, the publish
script's token, and the test user pool."""

from collections.abc import Iterator

import httpx
import pytest

from harness import bench, fake_iot, releases
from harness.browser_socket import Sockets
from harness.doorbell_link import Link
from harness.doorbells import Doorbell, mint
from harness.fake_iot import FakeIotCore
from harness.people import People
from harness.releases import Token


def pytest_sessionstart(session: pytest.Session) -> None:
    """Stop at once, with a pointer, when no server is running, rather than fail every test."""
    try:
        httpx.get(f"{bench.BASE_URL}/api/health", timeout=5.0)
    except httpx.TransportError:
        pytest.exit(f"Nothing answers at {bench.BASE_URL}. Start the bench first (README.md).", returncode=2)
    if bench.STAND_INS and not fake_iot.CERTIFICATE.is_file():
        pytest.exit(
            "The fake IoT Core has no certificate. Make one with `uv run python -m harness.fake_iot`, "
            "then start Node trusting it (README.md).",
            returncode=2,
        )


@pytest.fixture(scope="session", autouse=True)
def iot_core() -> Iterator[FakeIotCore | None]:
    """The fake IoT Core, for the whole run on a bench with the stand-ins:
    whatever a test does, the server can publish to a doorbell without
    waiting on a connection that is refused."""
    if not bench.STAND_INS:
        yield None
        return
    fake = FakeIotCore()
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture(scope="session")
def link(iot_core) -> Link:
    """The doorbells' link, for playing a doorbell on it. Skips the test without the stand-ins."""
    if iot_core is None:
        pytest.skip("needs the bench's stand-ins for IoT Core")
    return Link(iot_core)


@pytest.fixture
def doorbell() -> Doorbell:
    """A freshly minted doorbell, this test's alone."""
    return mint()


@pytest.fixture
def sockets() -> Iterator[Sockets]:
    """Browsers' sockets to /signal, closed when the test ends."""
    opened = Sockets()
    yield opened
    opened.close_all()


@pytest.fixture(scope="session")
def build_machine() -> Token:
    """The publish script's token. Skips the test on a server that has none."""
    token = releases.build_machine()
    if token is None:
        pytest.skip("needs the server's release token")
    return token


@pytest.fixture(scope="session")
def people() -> Iterator[People]:
    """The test user pool. Asked for only by tests that need people, so the
    doorbell's tests run without AWS. Everyone made is deleted at the end."""
    pool = People()
    pool.delete_leftovers()
    yield pool
    pool.delete_everyone_made()
