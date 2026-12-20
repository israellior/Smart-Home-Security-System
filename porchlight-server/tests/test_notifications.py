"""/api/push, in-process, with a real database and a fake network.

The contract tests pin what Node answers. These add what they can't see from
outside: the stored documents (Node's alert sender reads them), the cap of 20
per person, and delivery, where the test plays both the push service and the
browser that decrypts the message.
"""

import json
import secrets
from datetime import datetime, timedelta
from typing import Any

import http_ece
import httpx2
import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo.database import Database

from porchlight.notifications._routes import GONE, NOT_A_SUBSCRIPTION, NOT_ON, NOT_SET_UP, REFUSED
from tests.helpers import (
    FakeNetwork,
    KeyPair,
    SignedInAs,
    b64url,
    new_caller,
    new_key_pair,
    running,
    settings,
)

FCM = "fcm.googleapis.com"


def endpoint(host: str = FCM) -> str:
    return f"https://{host}/fcm/send/t-{secrets.token_hex(8)}"


def subscription(
    at: str | None = None, browser: KeyPair | None = None, auth: bytes | None = None
) -> dict[str, Any]:
    """What a browser's PushSubscription.toJSON() gives."""
    browser = browser or new_key_pair()
    return {
        "endpoint": at or endpoint(),
        "expirationTime": None,
        "keys": {"p256dh": browser.public_b64, "auth": b64url(auth or secrets.token_bytes(16))},
    }


def stored(db: Database[dict[str, Any]], at: str) -> dict[str, Any] | None:
    return db["pushsubscriptions"].find_one({"endpoint": at})


# The key


def test_the_key_is_the_public_half_of_the_pair(api: TestClient, vapid: KeyPair) -> None:
    answer = api.get("/api/push/key")

    assert answer.status_code == 200
    assert answer.json() == {"publicKey": vapid.public_b64}


def test_without_keys_the_key_is_503(mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs) -> None:
    with running(settings(mongodb_uri), network, signed_in) as api:
        answer = api.get("/api/push/key")

    assert answer.status_code == 503
    assert answer.json() == {"error": NOT_SET_UP}


def test_a_key_pair_that_doesnt_match_stops_the_server(mongodb_uri: str, network: FakeNetwork) -> None:
    mismatched = settings(
        mongodb_uri,
        vapid_public_key=new_key_pair().public_b64,
        vapid_private_key=SecretStr(new_key_pair().private_b64),
    )

    with pytest.raises(ValueError, match="public half"), running(mismatched, network, None):
        pass


# Saving


def test_saving_stores_it_as_nodes_mongoose_does(
    api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    body = subscription()

    answer = api.put("/api/push/subscriptions", json=body, headers={"User-Agent": "Firefox/150"})

    assert answer.status_code == 204
    document = stored(db, body["endpoint"])
    assert document is not None
    assert set(document) == {
        "_id", "endpoint", "user", "keys", "userAgent", "lastUsedAt", "createdAt", "updatedAt", "__v"
    }  # fmt: skip
    assert document["user"] == signed_in.caller.user_id
    assert document["keys"] == body["keys"]
    assert document["userAgent"] == "Firefox/150"
    assert document["lastUsedAt"] is None
    assert document["__v"] == 0
    assert isinstance(document["createdAt"], datetime)
    assert document["createdAt"] == document["updatedAt"]


def test_saving_again_updates_it_and_keeps_when_it_was_made(
    api: TestClient, db: Database[dict[str, Any]]
) -> None:
    body = subscription()
    api.put("/api/push/subscriptions", json=body)
    first = stored(db, body["endpoint"])

    again = api.put("/api/push/subscriptions", json=body, headers={"User-Agent": "x" * 500})

    assert again.status_code == 204
    second = stored(db, body["endpoint"])
    assert first is not None
    assert second is not None
    assert second["_id"] == first["_id"]
    assert second["createdAt"] == first["createdAt"]
    assert second["updatedAt"] >= first["updatedAt"]
    assert second["userAgent"] == "x" * 300


def test_someone_else_saving_the_same_browser_takes_it_over(
    api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    body = subscription()
    api.put("/api/push/subscriptions", json=body)

    signed_in.caller = new_caller()
    api.put("/api/push/subscriptions", json=body)

    document = stored(db, body["endpoint"])
    assert document is not None
    assert document["user"] == signed_in.caller.user_id
    assert db["pushsubscriptions"].count_documents({"endpoint": body["endpoint"]}) == 1


def test_each_person_keeps_their_newest_twenty(
    api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    bodies = [subscription() for _ in range(21)]
    for body in bodies:
        api.put("/api/push/subscriptions", json=body)

    assert db["pushsubscriptions"].count_documents({"user": signed_in.caller.user_id}) == 20
    assert stored(db, bodies[0]["endpoint"]) is None
    assert stored(db, bodies[-1]["endpoint"]) is not None


@pytest.mark.parametrize(
    "where",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com:8443/fcm/send/x",
        "https://example.com/push",
        "https://fcm.googleapis.com.example.com/x",
        "https://169.254.169.254/latest/meta-data/",
        "not a url",
        "https://" + "a" * 990 + ".fcm.googleapis.com/",
    ],
)
def test_only_a_push_service_is_accepted(api: TestClient, where: str) -> None:
    answer = api.put("/api/push/subscriptions", json=subscription(at=where))

    assert answer.status_code == 400
    assert answer.json() == {"error": NOT_A_SUBSCRIPTION}


@pytest.mark.parametrize(
    "keys",
    [
        {"p256dh": b64url(secrets.token_bytes(64)), "auth": b64url(secrets.token_bytes(16))},
        {"p256dh": b64url(secrets.token_bytes(65)), "auth": b64url(secrets.token_bytes(15))},
        {"p256dh": "any text at all", "auth": b64url(secrets.token_bytes(16))},
        {"p256dh": b64url(secrets.token_bytes(65))},
        {},
    ],
)
def test_keys_must_be_the_sizes_a_browsers_are(api: TestClient, keys: dict[str, str]) -> None:
    """Quirk 9: Node saved any text, which then failed on every send."""
    body = {"endpoint": endpoint(), "keys": keys}

    answer = api.put("/api/push/subscriptions", json=body)

    assert answer.status_code == 400
    assert answer.json() == {"error": NOT_A_SUBSCRIPTION}


@pytest.mark.parametrize("body", [None, [], "a string", {"endpoint": 5}])
def test_a_body_that_isnt_a_subscription_is_400(api: TestClient, body: Any) -> None:
    answer = api.put("/api/push/subscriptions", json=body)

    assert answer.status_code == 400


# Deleting


def test_deleting_removes_only_the_callers_own(
    api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    mine = subscription()
    api.put("/api/push/subscriptions", json=mine)
    owner = signed_in.caller

    signed_in.caller = new_caller()
    not_theirs = api.request("DELETE", "/api/push/subscriptions", json={"endpoint": mine["endpoint"]})
    assert not_theirs.status_code == 204
    assert stored(db, mine["endpoint"]) is not None

    signed_in.caller = owner
    deleted = api.request("DELETE", "/api/push/subscriptions", json={"endpoint": mine["endpoint"]})
    assert deleted.status_code == 204
    assert stored(db, mine["endpoint"]) is None


def test_deleting_needs_the_endpoint(api: TestClient) -> None:
    answer = api.request("DELETE", "/api/push/subscriptions", json={})

    assert answer.status_code == 400
    assert answer.json() == {"error": "endpoint is required"}


# Testing


def a_push_service(status: int, received: list[httpx2.Request]) -> Any:
    def answer(request: httpx2.Request) -> httpx2.Response:
        received.append(request)
        return httpx2.Response(status, text="from the push service")

    return answer


def test_a_test_reaches_the_browser_encrypted_and_signed(
    api: TestClient, db: Database[dict[str, Any]], network: FakeNetwork, vapid: KeyPair
) -> None:
    browser, secret = new_key_pair(), secrets.token_bytes(16)
    body = subscription(browser=browser, auth=secret)
    api.put("/api/push/subscriptions", json=body)
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    answer = api.post("/api/push/test", json={"endpoint": body["endpoint"]})

    assert answer.status_code == 204
    [sent] = received
    assert str(sent.url) == body["endpoint"]
    assert sent.headers["Content-Encoding"] == "aes128gcm"
    assert sent.headers["TTL"] == "300"
    assert sent.headers["Urgency"] == "high"
    # Only the browser can read it.
    message = json.loads(
        http_ece.decrypt(sent.content, private_key=browser.private, auth_secret=secret, version="aes128gcm")
    )
    assert message["title"] == "Notifications are on"
    assert message["tag"] == "test"
    # Signed with the server's key, for this push service only.
    scheme, _, parameters = sent.headers["Authorization"].partition(" ")
    fields = dict(part.split("=", 1) for part in parameters.split(", "))
    assert scheme == "vapid"
    assert fields["k"] == vapid.public_b64
    claims = jwt.decode(
        fields["t"], vapid.private.public_key(), algorithms=["ES256"], audience=f"https://{FCM}"
    )
    assert claims["sub"] == "https://app.example"
    document = stored(db, body["endpoint"])
    assert document is not None
    assert document["lastUsedAt"] is not None


def test_a_browser_the_push_service_dropped_is_410_and_forgotten(
    api: TestClient, db: Database[dict[str, Any]], network: FakeNetwork
) -> None:
    body = subscription()
    api.put("/api/push/subscriptions", json=body)
    network.answer(FCM, a_push_service(410, []))

    answer = api.post("/api/push/test", json={"endpoint": body["endpoint"]})

    assert answer.status_code == 410
    assert answer.json() == {"error": GONE}
    assert stored(db, body["endpoint"]) is None


@pytest.mark.parametrize("status", [429, 500, 503])
def test_any_other_refusal_is_502_and_the_subscription_stays(
    api: TestClient, db: Database[dict[str, Any]], network: FakeNetwork, status: int
) -> None:
    body = subscription()
    api.put("/api/push/subscriptions", json=body)
    network.answer(FCM, a_push_service(status, []))

    answer = api.post("/api/push/test", json={"endpoint": body["endpoint"]})

    assert answer.status_code == 502
    assert answer.json() == {"error": REFUSED}
    assert stored(db, body["endpoint"]) is not None


def test_an_unreachable_push_service_is_502(api: TestClient) -> None:
    body = subscription()
    api.put("/api/push/subscriptions", json=body)

    answer = api.post("/api/push/test", json={"endpoint": body["endpoint"]})

    assert answer.status_code == 502


def test_a_test_for_a_browser_never_saved_is_404(api: TestClient, network: FakeNetwork) -> None:
    answer = api.post("/api/push/test", json={"endpoint": endpoint()})

    assert answer.status_code == 404
    assert answer.json() == {"error": NOT_ON}
    assert network.requests == []


def test_without_keys_a_test_is_503(mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs) -> None:
    with running(settings(mongodb_uri), network, signed_in) as api:
        body = subscription()
        api.put("/api/push/subscriptions", json=body)
        answer = api.post("/api/push/test", json={"endpoint": body["endpoint"]})

    assert answer.status_code == 503
    assert answer.json() == {"error": NOT_SET_UP}


def test_five_tests_in_ten_minutes_then_429(api: TestClient) -> None:
    for _ in range(5):
        assert api.post("/api/push/test", json={"endpoint": endpoint()}).status_code == 404

    refused = api.post("/api/push/test", json={"endpoint": endpoint()})

    assert refused.status_code == 429
    assert 590 <= int(refused.headers["Retry-After"]) <= 600


def test_the_limit_is_shared_by_every_copy_of_the_server(
    mongodb_uri: str, network: FakeNetwork, vapid: KeyPair, signed_in: SignedInAs
) -> None:
    """Two copies, one database: the count is one count (quirk 3)."""
    app_settings = settings(
        mongodb_uri, vapid_public_key=vapid.public_b64, vapid_private_key=SecretStr(vapid.private_b64)
    )
    with running(app_settings, network, signed_in) as one, running(app_settings, network, signed_in) as two:
        for copy in (one, two, one, two, one):
            copy.post("/api/push/test", json={"endpoint": endpoint()})

        assert two.post("/api/push/test", json={"endpoint": endpoint()}).status_code == 429


def test_the_test_needs_the_endpoint(api: TestClient) -> None:
    answer = api.post("/api/push/test", json={"endpoint": None})

    assert answer.status_code == 400


def test_a_window_that_has_ended_starts_again(
    api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    for _ in range(6):
        api.post("/api/push/test", json={"endpoint": endpoint()})
    # Ten minutes pass: the window's end moves into the past.
    counter = db["ratelimits"].find_one({"_id": f"push-test:{signed_in.caller.user_id}"})
    assert counter is not None
    db["ratelimits"].update_one(
        {"_id": counter["_id"]}, {"$set": {"resetAt": counter["resetAt"] - timedelta(minutes=11)}}
    )

    assert api.post("/api/push/test", json={"endpoint": endpoint()}).status_code == 404
