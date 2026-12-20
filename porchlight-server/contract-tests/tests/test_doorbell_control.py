"""Update now and Wi-Fi: asking the doorbell to do something.

Only the owner may: both change the doorbell for everyone on it, and the app
offers them to the owner alone. Both ask the doorbell over its connection
and answer at once. What the doorbell then does reaches the app on its
socket.

The bench's doorbells are never connected (there is no IoT Core), so what is
tested here is who may ask, what is checked before asking, and the answer
for a doorbell that is offline. Not tested: 202 for a doorbell that is
online; "Already up to date" and "needs a software update first", which both
read what the doorbell said when it connected; and 404 before any release is
published, which only a fresh bench shows.
"""

import pytest

from harness.api import api, expect, expect_error
from harness.app import claimed_doorbell
from harness.people import Person
from harness.releases import published

A_NETWORK = {"ssid": "Home", "psk": "correct horse"}

ASKS = {
    "update-now": ("update", None),
    "scan-for-networks": ("wifi/scan", None),
    "join-a-network": ("wifi", A_NETWORK),
}


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def member(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def stranger(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def porch(owner, member):
    return claimed_doorbell(owner, member)


def ask(person: Person | None, doorbell_id: str, name: str, body: dict | None = None):
    what, usual = ASKS[name]
    return api(person).post(f"/api/devices/{doorbell_id}/{what}", json=body or usual)


def join(person: Person, doorbell_id: str, network: dict):
    return ask(person, doorbell_id, "join-a-network", network)


@pytest.mark.parametrize("name", ASKS)
def test_it_needs_a_sign_in(porch, name):
    expect(ask(None, porch.id, name), 401)


@pytest.mark.parametrize("name", ASKS)
def test_a_stranger_gets_404(porch, stranger, name):
    expect_error(ask(stranger, porch.id, name), 404)


@pytest.mark.parametrize("name", ASKS)
def test_a_member_may_not(porch, member, name):
    expect_error(ask(member, porch.id, name), 403)


def test_update_now_on_an_offline_doorbell_is_409(porch, owner, build_machine):
    """It takes the update the next time it is online overnight, as the error says."""
    published(build_machine)

    expect_error(ask(owner, porch.id, "update-now"), 409)


def test_scanning_from_an_offline_doorbell_is_409(porch, owner):
    expect_error(ask(owner, porch.id, "scan-for-networks"), 409)


@pytest.mark.parametrize(
    "network",
    [
        {"ssid": "s" * 32, "psk": "correct horse"},
        {"ssid": "€" * 10, "psk": "correct horse"},
        {"ssid": "Home", "psk": "p" * 8},
        {"ssid": "Home", "psk": "p" * 63},
        {"ssid": "Home", "psk": ""},
        {"ssid": "Home"},
    ],
    ids=[
        "ssid-32-bytes",
        "ssid-30-bytes-in-10-characters",
        "password-8",
        "password-63",
        "open-network-empty-password",
        "open-network-no-password",
    ],
)
def test_a_network_it_could_join_is_asked_of_the_doorbell(porch, owner, network):
    """409 is the offline answer, so everything before it was accepted."""
    expect_error(join(owner, porch.id, network), 409)


@pytest.mark.parametrize(
    "network",
    [
        {"psk": "correct horse"},
        {"ssid": "", "psk": "correct horse"},
        {"ssid": "   ", "psk": "correct horse"},
        {"ssid": "s" * 33, "psk": "correct horse"},
        {"ssid": "€" * 11, "psk": "correct horse"},
        {"ssid": 5, "psk": "correct horse"},
        {"ssid": "Home", "psk": "p" * 7},
        {"ssid": "Home", "psk": 12345678},
    ],
    ids=[
        "no-ssid",
        "ssid-empty",
        "ssid-only-spaces",
        "ssid-33-bytes",
        "ssid-33-bytes-in-11-characters",
        "ssid-a-number",
        "password-7",
        "password-a-number",
    ],
)
def test_a_network_that_cannot_be_is_400(porch, owner, network):
    """An SSID is at most 32 bytes, not characters; a WPA2 password at least 8 characters."""
    expect_error(join(owner, porch.id, network), 400)
