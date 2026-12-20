"""/api/push: the browser notifications that carry an alert.

The app gets the server's public key (no sign-in needed), subscribes the
browser with it, and saves the subscription. It saves it again every time it
opens, deletes it when notifications are turned off or the person signs out,
and asks for a test notification to this browser only.

The only way to see that a subscription was saved is to send to it, because
no route lists them. Sending goes to a real push service (Google's,
Mozilla's, Apple's or Microsoft's), so these tests never ask for a test
notification on a subscription the caller holds. They pin everything up to
the send: which subscriptions are accepted, the refusals, and the limit on
tests. These are not tested here: delivery (204, 410 when the push service
has dropped the subscription, 502 for any other failure), the cap of 20
subscriptions per person, and that signing out everywhere or deleting the
account drops them.
"""

import base64
import secrets

import httpx
import pytest

from harness import bench
from harness.api import api, expect, expect_error
from harness.doorbells import random_id
from harness.people import Person

KEY = "/api/push/key"
SUBSCRIPTIONS = "/api/push/subscriptions"
TEST = "/api/push/test"

MAX_ENDPOINT = 1000
TESTS_PER_TEN_MINUTES = 5

PUSH_SERVICES = (
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "web.push.apple.com",
    "wns2-par02p.notify.windows.com",
)
"""Where Chrome, Firefox, Safari and Edge put their subscriptions."""


@pytest.fixture(scope="module")
def owner(people):
    """Asks for three test notifications, out of the five allowed in ten minutes."""
    return people.sign_up()


@pytest.fixture(scope="module")
def someone_else(people):
    return people.sign_up()


def b64url(size: int) -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(size)).rstrip(b"=").decode()


def endpoint(host: str = "fcm.googleapis.com") -> str:
    return f"https://{host}/fcm/send/ct-{random_id(16)}"


def subscription(at: str | None = None) -> dict:
    """What the browser's PushSubscription.toJSON() gives, which the app
    sends as it is. The keys are the real sizes: 65 bytes and 16."""
    return {
        "endpoint": at or endpoint(),
        "expirationTime": None,
        "keys": {"p256dh": b64url(65), "auth": b64url(16)},
    }


def save(person: Person, body: dict) -> httpx.Response:
    return api(person).put(SUBSCRIPTIONS, json=body)


def ask_for_a_test(person: Person, at: str) -> httpx.Response:
    return api(person).post(TEST, json={"endpoint": at})


# The public key


@pytest.mark.skipif(not bench.PUSH, reason="only on a server with push keys")
def test_the_key_is_public_and_one_a_browser_takes():
    """A browser subscribes only with a P-256 public key: 65 bytes, starting with 4."""
    key = expect(api().get(KEY), 200)["publicKey"]

    raw = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    assert (len(raw), raw[0]) == (65, 4)


@pytest.mark.skipif(bench.PUSH, reason="only on a server without push keys")
def test_without_push_keys_the_key_is_503():
    """503 even though nobody signed in: the key is public, so the
    question is only whether there is one."""
    expect_error(api().get(KEY), 503)


# Saving a subscription


def test_saving_is_204_and_so_is_saving_it_again(owner):
    """The app saves the same subscription every time it opens."""
    body = subscription()

    expect(save(owner, body), 204)
    expect(save(owner, body), 204)


@pytest.mark.parametrize("host", PUSH_SERVICES)
def test_every_browsers_push_service_is_accepted(owner, host):
    expect(save(owner, subscription(endpoint(host))), 204)


@pytest.mark.parametrize(
    "where",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com:8443/fcm/send/x",
        "https://example.com/x",
        "https://fcm.googleapis.com.example.com/x",
        "https://notfcm.googleapis.com/x",
        "https://169.254.169.254/latest/meta-data",
        "not an address",
        42,
        None,
    ],
    ids=[
        "http",
        "a-port",
        "elsewhere",
        "push-service-as-prefix",
        "push-service-as-suffix",
        "instance-metadata",
        "not-an-address",
        "a-number",
        "missing",
    ],
)
def test_only_a_push_service_is_accepted(owner, where):
    """The server sends to whatever address it saves. Anything but a push
    service over https would let anyone point it at any address."""
    body = subscription()
    if where is None:
        del body["endpoint"]
    else:
        body["endpoint"] = where

    expect_error(save(owner, body), 400)


def test_the_endpoint_is_at_most_1000_characters(owner):
    def of_length(length: int) -> str:
        start = endpoint() + "-"
        return start + "x" * (length - len(start))

    expect(save(owner, subscription(of_length(MAX_ENDPOINT))), 204)
    expect_error(save(owner, subscription(of_length(MAX_ENDPOINT + 1))), 400)


@pytest.mark.parametrize(
    "keys",
    [
        None,
        {"auth": b64url(16)},
        {"p256dh": b64url(65)},
        {"p256dh": 5, "auth": b64url(16)},
        {"p256dh": "x" * 201, "auth": b64url(16)},
        {"p256dh": b64url(65), "auth": "x" * 101},
    ],
    ids=["no-keys", "no-p256dh", "no-auth", "p256dh-not-text", "p256dh-too-long", "auth-too-long"],
)
def test_a_subscription_needs_both_keys(owner, keys):
    body = subscription()
    if keys is None:
        del body["keys"]
    else:
        body["keys"] = keys

    expect_error(save(owner, body), 400)


def test_saving_needs_a_sign_in():
    expect(api().put(SUBSCRIPTIONS, json=subscription()), 401)


# Deleting one


def test_deleting_needs_the_endpoint(owner):
    expect_error(api(owner).delete(SUBSCRIPTIONS, json={}), 400)


def test_deleting_is_204_whether_or_not_there_was_one(owner):
    """The app deletes on signing out and doesn't wait to see what happened."""
    body = subscription()
    expect(save(owner, body), 204)

    expect(api(owner).delete(SUBSCRIPTIONS, json={"endpoint": body["endpoint"]}), 204)
    expect(api(owner).delete(SUBSCRIPTIONS, json={"endpoint": body["endpoint"]}), 204)
    expect(api(owner).delete(SUBSCRIPTIONS, json={"endpoint": endpoint()}), 204)


def test_deleting_needs_a_sign_in():
    expect(api().delete(SUBSCRIPTIONS, json={"endpoint": endpoint()}), 401)


# A test notification


def test_a_test_needs_a_sign_in():
    expect(api().post(TEST, json={"endpoint": endpoint()}), 401)


def test_a_test_needs_the_endpoint(owner):
    expect_error(api(owner).post(TEST, json={}), 400)


def test_a_test_for_a_browser_never_saved_is_404(owner):
    """The app says notifications are not on for this browser."""
    expect_error(ask_for_a_test(owner, endpoint()), 404)


def test_a_test_after_deleting_is_404(owner):
    body = subscription()
    expect(save(owner, body), 204)
    expect(api(owner).delete(SUBSCRIPTIONS, json={"endpoint": body["endpoint"]}), 204)

    expect_error(ask_for_a_test(owner, body["endpoint"]), 404)


def test_a_browser_saved_by_someone_else_is_no_longer_yours(owner, someone_else):
    """One browser, two accounts: the subscription goes with whoever saved
    it last, so an alert reaches the person signed in and not both."""
    body = subscription()
    expect(save(owner, body), 204)
    expect(save(someone_else, body), 204)

    expect_error(ask_for_a_test(owner, body["endpoint"]), 404)


def test_five_tests_in_ten_minutes_then_429(people):
    """Each test is a call to someone else's push service. The count is per
    person, and a test for a browser without a subscription counts too."""
    newcomer = people.sign_up()
    for _ in range(TESTS_PER_TEN_MINUTES):
        expect_error(ask_for_a_test(newcomer, endpoint()), 404)

    refused = ask_for_a_test(newcomer, endpoint())

    expect_error(refused, 429)
    assert 0 < int(refused.headers["Retry-After"]) <= 600
