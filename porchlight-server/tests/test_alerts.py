"""An event's alert, pushed to whoever on the doorbell wants it
(notifications/_alerts.py), in-process with a real database. The test plays
the push service and the browser that decrypts the message.

The contract tests can't see this: nothing on the bench receives a push,
and the delivery log is never answered over HTTP.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import http_ece
import httpx2
from fastapi.testclient import TestClient
from pymongo.database import Database

from porchlight.notifications._alerts import EMAIL_NOT_SET_UP, NO_SUBSCRIPTION, WEBPUSH_NOT_SET_UP
from porchlight.shared.database import js_time
from tests.helpers import (
    FakeNetwork,
    HeardNews,
    KeyPair,
    Porch,
    SignedInAs,
    a_person,
    a_porch,
    new_key_pair,
    running,
    settings,
    settle,
)
from tests.test_notifications import FCM, a_push_service, subscription

DELIVERY_FIELDS = {
    "_id", "user", "device", "event", "channel", "status", "reason", "__v", "createdAt", "updatedAt"
}  # fmt: skip
"""A NotificationDelivery's fields as Node's Mongoose writes them (observed on the bench)."""


class Browser:
    """The caller's browser: subscribed, and able to read what it's sent."""

    def __init__(self, api: TestClient) -> None:
        self.keys: KeyPair = new_key_pair()
        self.secret = b"0123456789abcdef"
        self.body = subscription(browser=self.keys, auth=self.secret)
        assert api.put("/api/push/subscriptions", json=self.body).status_code == 204

    def read(self, request: httpx2.Request) -> dict[str, Any]:
        return json.loads(
            http_ece.decrypt(
                request.content, private_key=self.keys.private, auth_secret=self.secret, version="aes128gcm"
            )
        )


def deliveries(db: Database[dict[str, Any]], porch: Porch) -> list[dict[str, Any]]:
    return list(db["notificationdeliveries"].find({"device": porch.id}))


def by_person(rows: list[dict[str, Any]]) -> dict[Any, set[tuple[str, str, str]]]:
    found: dict[Any, set[tuple[str, str, str]]] = {}
    for row in rows:
        found.setdefault(row["user"], set()).add((row["channel"], row["status"], row["reason"]))
    return found


def ring(api: TestClient, porch: Porch, **body: Any) -> dict[str, Any]:
    answer = api.post(porch.events, json={"type": "ring", **body})
    assert answer.status_code in (200, 201), answer.text
    settle(api)
    return answer.json()["event"]


def motion(api: TestClient, porch: Porch, **body: Any) -> dict[str, Any]:
    return ring(api, porch, type="motion", **body)


def test_a_ring_reaches_whoever_wants_it_and_every_attempt_is_logged(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db, name="Front door")
    me = a_person(db, porch, user_id=signed_in.caller.user_id)
    browser = Browser(events_api)
    not_ringing = a_person(db, porch, ring=False, role="member")
    unsubscribed = a_person(db, porch, role="member")
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    event = ring(events_api, porch)

    [sent] = received
    assert str(sent.url) == browser.body["endpoint"]
    assert sent.headers["Urgency"] == "high"
    at = datetime.fromisoformat(event["at"])
    assert browser.read(sent) == {
        "title": "Someone rang the bell",
        "body": "Someone is at Front door",
        "url": f"/devices/{porch.id}/activity",
        "tag": f"ring-{porch.id}",
        "timestamp": int(at.timestamp() * 1000),
    }
    rows = deliveries(db, porch)
    assert {frozenset(row) for row in rows} == {frozenset(DELIVERY_FIELDS)}
    assert {str(row["event"]) for row in rows} == {event["_id"]}
    assert by_person(rows) == {
        me: {("webPush", "sent", ""), ("email", "skipped", EMAIL_NOT_SET_UP)},
        unsubscribed: {("webPush", "skipped", NO_SUBSCRIPTION), ("email", "skipped", EMAIL_NOT_SET_UP)},
    }
    assert not_ringing not in by_person(rows)
    stored = db["pushsubscriptions"].find_one({"endpoint": browser.body["endpoint"]})
    assert stored is not None
    assert stored["lastUsedAt"] is not None


def test_a_visitor_the_doorbell_knows_is_named(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db, name="Back gate")
    a_person(db, porch, user_id=signed_in.caller.user_id)
    browser = Browser(events_api)
    db["people"].insert_one({"device": porch.id, "personId": "p1", "name": "Noa"})
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    ring(events_api, porch, meta={"faces": [{"person": "p1"}]})
    motion(events_api, porch, meta={"faces": [{"person": "p1"}]})

    ringing, moving = (browser.read(request) for request in received)
    assert (ringing["title"], ringing["body"]) == ("Noa rang the bell", "At Back gate")
    assert (moving["title"], moving["body"]) == ("Noa is at the door", "At Back gate")
    assert moving["tag"] == f"motion-{porch.id}"


def test_motion_buzzes_once_in_three_minutes_and_rings_always(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    browser = Browser(events_api)
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    motion(events_api, porch)
    motion(events_api, porch)
    ring(events_api, porch)
    ring(events_api, porch)

    read = [browser.read(request) for request in received]
    assert [message["title"] for message in read] == [
        "Motion detected",
        "Someone rang the bell",
        "Someone rang the bell",
    ]
    assert [request.headers["Urgency"] for request in received] == ["normal", "high", "high"]
    doorbell = db["devices"].find_one({"_id": porch.id})
    assert doorbell is not None
    assert isinstance(doorbell["motionAlertedAt"], datetime)


def test_motion_after_the_three_minutes_buzzes_again(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db, motionAlertedAt=datetime.now(UTC) - timedelta(minutes=3, seconds=1))
    a_person(db, porch, user_id=signed_in.caller.user_id)
    Browser(events_api)
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    motion(events_api, porch)

    assert len(received) == 1


def test_an_alert_held_through_an_outage_goes_in_activity_not_on_a_lock_screen(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    Browser(events_api)
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    ring(events_api, porch, at=js_time(datetime.now(UTC) - timedelta(minutes=11)))

    assert received == []
    assert deliveries(db, porch) == []


def test_an_upgrade_is_pushed_and_a_duplicate_is_not(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    browser = Browser(events_api)
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    motion(events_api, porch, eventId="e1")
    motion(events_api, porch, eventId="e1")
    ring(events_api, porch, eventId="e1")
    ring(events_api, porch, eventId="e1")

    assert [browser.read(request)["title"] for request in received] == [
        "Motion detected",
        "Someone rang the bell",
    ]


def test_someone_who_deleted_their_account_isnt_alerted(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    Browser(events_api)
    db["users"].delete_one({"_id": signed_in.caller.user_id})
    received: list[httpx2.Request] = []
    network.answer(FCM, a_push_service(201, received))

    ring(events_api, porch)

    assert received == []
    assert deliveries(db, porch) == []


def test_a_browser_the_push_service_dropped_is_forgotten_and_logged_as_failed(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db)
    me = a_person(db, porch, user_id=signed_in.caller.user_id)
    browser = Browser(events_api)
    network.answer(FCM, a_push_service(410, []))

    ring(events_api, porch)

    assert by_person(deliveries(db, porch))[me] == {
        ("webPush", "failed", "410: from the push service"),
        ("email", "skipped", EMAIL_NOT_SET_UP),
    }
    assert db["pushsubscriptions"].find_one({"endpoint": browser.body["endpoint"]}) is None


def test_without_push_keys_every_delivery_says_so(
    mongodb_uri: str, db: Database[dict[str, Any]], signed_in: SignedInAs, network: FakeNetwork
) -> None:
    porch = a_porch(db)
    me = a_person(db, porch, user_id=signed_in.caller.user_id)

    with running(settings(mongodb_uri), network, signed_in, news=HeardNews()) as api:
        ring(api, porch)

    assert by_person(deliveries(db, porch)) == {
        me: {("webPush", "skipped", WEBPUSH_NOT_SET_UP), ("email", "skipped", EMAIL_NOT_SET_UP)}
    }
    assert network.requests == []
