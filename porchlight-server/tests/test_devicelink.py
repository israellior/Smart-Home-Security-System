"""The doorbells' link, in-process, with a real database (module 8): the inbox
reader and what each module does with what it hands them, the update round,
the doorbell's certificate and its /self, and the worker.

The contract tests pin what a doorbell and the app see from outside. These
add what they can't: what is stored, field for field as Node's Mongoose
writes it; the ordering rules (presence by version and time, reports and
hellos by the doorbell's clock); what Node is ordered to do; what each
outcome does to the queue; and the failures that may pass.
"""

import asyncio
import base64
import json
import logging
import secrets
import threading
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from bson import ObjectId
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from pymongo.database import Database

from porchlight import doorbells, liveview, worker
from porchlight.devicelink import Inbox, Message, Outcome
from porchlight.doorbells._certificates import Certificate, SigningRefused
from porchlight.doorbells._issuing import NO_IOT, NOT_A_REQUEST, TOO_SOON
from porchlight.shared.database import now
from porchlight.shared.redis import CallStatus, DoorbellPresence, LinkReading, order_message
from porchlight.shared.resources import Resources
from porchlight.updates._round import RESTARTED, STOPPED_REPORTING, local_hour, update_round
from tests.helpers import (
    FakeNetwork,
    HeardNews,
    HeardOrders,
    Porch,
    RecordingLink,
    a_porch,
    resources_of,
    running,
    settings,
)

EXAMPLE_ACCOUNT = "123456789012"
"""AWS's own example account, for the ARNs the stand-ins answer with."""

RUNNING = "ut-1.0"


# The queue, the parts, and messages as IoT Core's rules write them


@dataclass
class MemoryQueue:
    """The inbox's queue in memory: batches handed out in turn, then nothing."""

    batches: list[list[Message]] = field(default_factory=list[list[Message]])
    deleted: list[Message] = field(default_factory=list[Message])
    postponed: list[tuple[Message, int]] = field(default_factory=list[tuple[Message, int]])
    drained: Callable[[], None] | None = None
    """Runs when the batches have run out: the test's way to stop the reader."""
    failing_receives: int = 0

    @property
    def name(self) -> str:
        return "porchlight-device-inbox"

    async def receive(self) -> list[Message]:
        if self.failing_receives:
            self.failing_receives -= 1
            raise ConnectionError("SQS can't be reached")
        if self.batches:
            return self.batches.pop(0)
        if self.drained is not None:
            self.drained()
        await asyncio.sleep(0.01)
        return []

    async def delete(self, messages: list[Message]) -> list[str]:
        self.deleted += messages
        return []

    async def postpone(self, message: Message, seconds: int) -> None:
        self.postponed.append((message, seconds))


@dataclass
class Parts:
    news: HeardNews = field(default_factory=HeardNews)
    orders: HeardOrders = field(default_factory=HeardOrders)
    link: RecordingLink = field(default_factory=RecordingLink)


@pytest.fixture
def parts() -> Parts:
    return Parts()


@pytest.fixture
def app(mongodb_uri: str, network: FakeNetwork, parts: Parts) -> Iterator[TestClient]:
    """The api with IoT Core set up (a stand-in for every part of it), as the
    worker's resources are; its live news, orders and doorbell link heard."""
    app_settings = settings(
        mongodb_uri,
        iot_data_endpoint="https://iot.example",
        iot_device_policy="porchlight-test",
        video_credentials_endpoint="credentials.iot.example",
        video_role_alias="porchlight-test-video",
        # A stand-in's address, never called: photo links are signed offline.
        storage_bucket="porchlight-test",
        storage_endpoint="http://s3.example",
        storage_access_key_id="test",
        storage_secret_access_key=SecretStr("test-secret"),
    )
    with running(
        app_settings, network, None, news=parts.news, orders=parts.orders, link=parts.link
    ) as client:
        yield client


def r_of(app: TestClient) -> Resources:
    return resources_of(app)


def call[T](app: TestClient, work: Callable[[], Awaitable[T]]) -> T:
    """Runs `work` on the api's own event loop, where its resources live."""
    portal = app.portal
    assert portal is not None
    return portal.call(work)


def millis(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def up(
    device_id: str,
    kind: str,
    payload: object,
    *,
    said_at: datetime | None = None,
    client_id: str | None = "same",
) -> Message:
    """What the doorbell `device_id` publishes on porchlight/<it>/up/<kind>."""
    envelope: dict[str, object] = {
        "topic": f"porchlight/{device_id}/up/{kind}",
        "receivedAt": millis(said_at or now()),
        "payload": base64.b64encode(
            (payload if isinstance(payload, str) else json.dumps(payload)).encode()
        ).decode(),
    }
    if client_id is not None:
        envelope["clientId"] = device_id if client_id == "same" else client_id
    return Message(body=json.dumps(envelope), receipt=secrets.token_hex(6))


def presence(
    device_id: str, connected: bool, *, version: int, at: datetime, reason: str | None = None
) -> Message:
    """IoT Core's own event for a client connecting or going."""
    event: dict[str, object] = {
        "clientId": device_id,
        "versionNumber": version,
        "timestamp": millis(at),
        "eventType": "connected" if connected else "disconnected",
    }
    if reason:
        event["disconnectReason"] = reason
    envelope = {
        "topic": f"$aws/events/presence/{'connected' if connected else 'disconnected'}/{device_id}",
        "receivedAt": millis(at),
        "payload": base64.b64encode(json.dumps(event).encode()).decode(),
    }
    return Message(body=json.dumps(envelope), receipt=secrets.token_hex(6))


def handle(app: TestClient, message: Message, *, clock: Callable[[], datetime] = now) -> Outcome:
    inbox = Inbox(r_of(app), MemoryQueue(), clock=clock)
    return call(app, lambda: inbox.handle(message))


def stored(db: Database[dict[str, Any]], porch: Porch) -> dict[str, Any]:
    found = db["devices"].find_one({"_id": porch.id})
    assert found is not None
    return found


def settle(app: TestClient) -> None:
    call(app, r_of(app).background.idle)


# The envelope and the route


def test_an_envelope_that_isnt_one_is_left_for_the_dead_letter_queue(
    app: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    for body in ("{", "[]", json.dumps({"topic": "porchlight/x/up/hello"}), json.dumps({"payload": "e30="})):
        assert handle(app, Message(body=body, receipt="r")) is Outcome.KEEP
    assert "unreadable envelope, leaving it for the dead-letter queue" in caplog.text


def test_a_topic_nobody_handles_is_dropped(app: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    message = up("porch-x", "hello", {})
    body = json.loads(message.body)
    body["topic"] = "porchlight/porch-x/down/hello"

    assert handle(app, Message(body=json.dumps(body), receipt="r")) is Outcome.DROP
    assert "dropped - no route for porchlight/porch-x/down/hello" in caplog.text


def test_a_type_the_doorbell_may_not_send_is_dropped(app: TestClient, db: Database[dict[str, Any]]) -> None:
    porch = a_porch(db)

    assert handle(app, up(porch.device_id, "update", {})) is Outcome.DROP
    assert handle(app, up(porch.device_id, "removed", {})) is Outcome.DROP


def test_a_message_from_a_client_that_isnt_the_doorbell_is_dropped(
    app: TestClient, db: Database[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    porch = a_porch(db)

    assert handle(app, up(porch.device_id, "hello", {}, client_id="someone-else")) is Outcome.DROP
    assert handle(app, up(porch.device_id, "hello", {}, client_id=None)) is Outcome.DROP
    assert 'published by client "undefined"' in caplog.text
    assert stored(db, porch).get("firmware") is None


def test_a_payload_that_isnt_a_json_object_is_dropped(app: TestClient, db: Database[dict[str, Any]]) -> None:
    porch = a_porch(db)

    for payload in ("[]", "nonsense", "7", '{"version": NaN}'):
        assert handle(app, up(porch.device_id, "hello", payload)) is Outcome.DROP


def test_an_old_reading_is_dropped_and_an_old_alert_is_not(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)
    old = now() - timedelta(seconds=61)

    assert handle(app, up(porch.device_id, "link", {"rssi": -60}, said_at=old)) is Outcome.DROP
    assert handle(app, up(porch.device_id, "call-status", {"state": "live"}, said_at=old)) is Outcome.DROP
    assert parts.orders.given == []
    alert = {"eventId": "evt-old-1", "kind": "ring", "at": old.isoformat()}
    assert handle(app, up(porch.device_id, "event", alert, said_at=old)) is Outcome.DONE


def test_a_message_from_a_doorbell_that_isnt_there_is_dropped(app: TestClient) -> None:
    assert handle(app, up("porch-gone", "hello", {"version": RUNNING})) is Outcome.DROP


def test_a_failure_that_may_pass_is_kept_to_try_again(
    app: TestClient, db: Database[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    porch = a_porch(db)

    async def database_down(*args: object, **kwargs: object) -> None:
        raise ConnectionError("the database can't be reached")

    monkeypatch.setattr(doorbells, "with_device_id", database_down)

    assert handle(app, up(porch.device_id, "hello", {"version": RUNNING})) is Outcome.RETRY


# Reading: what each outcome does to the queue


def test_reading_deletes_what_was_handled_or_dropped_and_leaves_the_rest(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db)
    handled = up(porch.device_id, "hello", {"version": RUNNING})
    dropped = up("porch-gone", "hello", {})
    unreadable = Message(body="{", receipt="r")
    stopping = asyncio.Event()
    queue = MemoryQueue(batches=[[handled, dropped, unreadable]])
    queue.drained = stopping.set

    call(app, lambda: Inbox(r_of(app), queue).read(stopping))

    assert queue.deleted == [handled, dropped]


def test_a_failure_that_may_pass_pauses_reading_until_the_database_answers(
    app: TestClient,
    db: Database[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    porch = a_porch(db)
    calls = 0

    async def once_down(r: object, device_id: str) -> object:
        nonlocal calls
        calls += 1
        raise ConnectionError("down")

    monkeypatch.setattr(doorbells, "with_device_id", once_down)
    stopping = asyncio.Event()
    queue = MemoryQueue(batches=[[up(porch.device_id, "hello", {})]])
    queue.drained = stopping.set
    caplog.set_level(logging.INFO)

    call(app, lambda: Inbox(r_of(app), queue).read(stopping))

    assert queue.deleted == []
    assert "paused until the database answers" in caplog.text
    assert "the database answers again - reading" in caplog.text


def test_reading_waits_and_asks_again_when_sqs_fails(
    app: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import porchlight.devicelink._inbox as inbox

    async def no_wait(stopping: asyncio.Event, seconds: float) -> None:
        return None

    monkeypatch.setattr(inbox, "_rest", no_wait)
    stopping = asyncio.Event()
    queue = MemoryQueue(failing_receives=2)
    queue.drained = stopping.set

    call(app, lambda: Inbox(r_of(app), queue).read(stopping))

    assert "receive failed (ConnectionError), again in 1s" in caplog.text
    assert "receive failed (ConnectionError), again in 2s" in caplog.text


# hello: the software, then the faces


def test_a_hello_stores_what_the_doorbell_runs_as_node_does(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)
    said_at = now() - timedelta(seconds=3)
    hello = {
        "version": RUNNING,
        "updater": True,
        "wifi": True,
        "kvsCall": "yes",
        "setupSsid": "Porchlight-1234",
    }

    assert handle(app, up(porch.device_id, "hello", hello, said_at=said_at)) is Outcome.DONE

    doorbell = stored(db, porch)
    assert doorbell["firmware"] == {
        "version": RUNNING,
        "updater": True,
        "wifi": True,
        "kvsCall": False,
        "reportedAt": said_at,
    }
    assert list(doorbell["firmware"]) == ["version", "updater", "wifi", "kvsCall", "reportedAt"]
    assert doorbell["setupSsid"] == "Porchlight-1234"
    [software] = parts.news.frames("software")
    assert software["firmware"]["version"] == RUNNING


def test_a_hello_without_its_setup_network_keeps_the_one_stored(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db, setupSsid="Porchlight-1234")

    handle(app, up(porch.device_id, "hello", {"version": RUNNING, "setupSsid": "x" * 33}))

    assert stored(db, porch)["setupSsid"] == "Porchlight-1234"


def test_an_older_hello_than_the_one_stored_changes_nothing(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    newer = now() - timedelta(seconds=5)
    porch = a_porch(
        db,
        firmware={"version": "ut-2.0", "updater": True, "wifi": True, "kvsCall": False, "reportedAt": newer},
        faces=None,
        facesRevision=4,
    )
    hello = {"version": RUNNING, "faces": {"model": "m", "revision": 1}}

    assert (
        handle(app, up(porch.device_id, "hello", hello, said_at=newer - timedelta(seconds=1))) is Outcome.DONE
    )

    doorbell = stored(db, porch)
    assert doorbell["firmware"]["version"] == "ut-2.0"
    assert doorbell["faces"] is None
    assert parts.news.told == []


def an_update(
    state: str, version: str = "ut-2.0", *, ago: timedelta = timedelta(minutes=5)
) -> dict[str, Any]:
    at = now() - ago
    return {
        "state": state,
        "version": version,
        "fromVersion": RUNNING,
        "error": None,
        "progress": None,
        "startedAt": at,
        "changedAt": at,
        "finishedAt": None,
    }


def test_coming_back_on_the_new_version_is_a_trial(app: TestClient, db: Database[dict[str, Any]]) -> None:
    porch = a_porch(db, update=an_update("rebooting"))

    handle(app, up(porch.device_id, "hello", {"version": "ut-2.0", "updater": True}))

    update = stored(db, porch)["update"]
    assert (update["state"], update["error"], update["finishedAt"]) == ("trial", None, None)


def test_coming_back_on_the_old_version_is_a_rollback(app: TestClient, db: Database[dict[str, Any]]) -> None:
    porch = a_porch(db, update=an_update("trial"))

    handle(app, up(porch.device_id, "hello", {"version": RUNNING}))

    doorbell = stored(db, porch)
    assert doorbell["update"]["state"] == "rolled-back"
    assert doorbell["update"]["error"] == f"Went back to {RUNNING}"
    assert doorbell["update"]["finishedAt"] is not None
    assert doorbell["failedVersion"] == "ut-2.0"


def test_coming_back_with_no_version_says_the_factory_one(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db, update=an_update("rebooting"))

    handle(app, up(porch.device_id, "hello", {"version": ""}))

    assert stored(db, porch)["update"]["error"] == "Went back to the factory version"


def test_a_doorbell_behind_on_its_faces_is_sent_the_list_on_its_hello_even_if_stored_offline(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db, connected=False, facesRevision=3)
    said_at = now()

    handle(
        app,
        up(
            porch.device_id,
            "hello",
            {"version": RUNNING, "faces": {"model": "m" * 70, "revision": 2.0}},
            said_at=said_at,
        ),
    )

    assert stored(db, porch)["faces"] == {"model": "m" * 64, "revision": 2, "reportedAt": said_at}
    [sent] = parts.link.to(porch.device_id)
    assert (sent["type"], sent["revision"]) == ("faces-sync", 3)


def test_a_doorbell_with_the_current_list_or_no_faces_is_sent_nothing(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    current = a_porch(db, facesRevision=3)
    without = a_porch(db, facesRevision=3)

    handle(app, up(current.device_id, "hello", {"faces": {"model": "m", "revision": 3}}))
    handle(app, up(without.device_id, "hello", {"faces": None}))

    assert parts.link.published == []
    assert stored(db, without)["faces"] is None


# event: stored, then acknowledged


def test_an_alert_is_stored_and_acknowledged_with_the_kind_sent(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)
    alert = {"eventId": "evt-1", "kind": "ring", "at": now().isoformat(), "meta": {"source": "button"}}

    assert handle(app, up(porch.device_id, "event", alert)) is Outcome.DONE
    settle(app)

    assert db["events"].count_documents({"device": porch.id, "eventId": "evt-1"}) == 1
    assert parts.link.to(porch.device_id) == [
        {"type": "event-ack", "eventId": "evt-1", "kind": "ring", "ok": True}
    ]
    assert [frame["event"]["type"] for frame in parts.news.frames("event")] == ["ring"]


def test_a_motion_after_its_ring_is_acknowledged_as_motion(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)
    at = now().isoformat()

    handle(app, up(porch.device_id, "event", {"eventId": "evt-2", "kind": "ring", "at": at}))
    handle(app, up(porch.device_id, "event", {"eventId": "evt-2", "kind": "motion", "at": at}))
    settle(app)

    assert [ack["kind"] for ack in parts.link.to(porch.device_id)] == ["ring", "motion"]
    assert len(parts.news.frames("event")) == 1


def test_an_alert_that_will_never_be_right_is_refused_for_good(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)

    handle(
        app, up(porch.device_id, "event", {"eventId": "evt-3", "kind": "doorknock", "at": now().isoformat()})
    )
    handle(app, up(porch.device_id, "event", {"kind": "ring"}))

    assert parts.link.to(porch.device_id) == [
        {
            "type": "event-ack",
            "eventId": "evt-3",
            "kind": "doorknock",
            "ok": False,
            "error": 'Unknown kind "doorknock"',
        },
        {"type": "event-ack", "kind": "ring", "ok": False, "error": "eventId must be a non-empty string"},
    ]


def test_an_alert_that_failed_is_not_acknowledged(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts, monkeypatch: pytest.MonkeyPatch
) -> None:
    import porchlight.events._from_doorbell as from_doorbell

    porch = a_porch(db)

    async def database_down(*args: object, **kwargs: object) -> None:
        raise ConnectionError("down")

    monkeypatch.setattr(from_doorbell, "ingest", database_down)

    assert handle(app, up(porch.device_id, "event", {"eventId": "evt-4", "kind": "ring"})) is Outcome.RETRY
    assert parts.link.published == []


def test_an_acknowledgement_goes_to_a_doorbell_stored_as_away() -> None:
    from porchlight.shared.doorbell_link import rule_for

    rule = rule_for({"type": "event-ack"})

    assert (rule.when_offline, rule.expiry) == (True, None)


# update-status: the doorbell's progress, by its own clock


def test_progress_is_stored_clamped_and_told(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db, update=an_update("sent"))
    said_at = now()

    handle(
        app,
        up(
            porch.device_id,
            "update-status",
            {"state": "downloading", "version": "ut-2.0", "progress": 1.7},
            said_at=said_at,
        ),
    )

    update = stored(db, porch)["update"]
    assert (update["state"], update["progress"], update["changedAt"]) == ("downloading", 1, said_at)
    assert parts.news.frames("software")[-1]["update"]["state"] == "downloading"


def test_a_late_report_cant_take_back_a_newer_one(app: TestClient, db: Database[dict[str, Any]]) -> None:
    porch = a_porch(db, update=an_update("sent"))
    at = now()

    handle(
        app, up(porch.device_id, "update-status", {"state": "installing", "version": "ut-2.0"}, said_at=at)
    )
    handle(
        app,
        up(
            porch.device_id,
            "update-status",
            {"state": "downloading", "version": "ut-2.0", "progress": 0.5},
            said_at=at - timedelta(seconds=2),
        ),
    )

    assert stored(db, porch)["update"]["state"] == "installing"


def test_a_report_about_another_version_changes_nothing(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db, update=an_update("sent"))

    handle(app, up(porch.device_id, "update-status", {"state": "installing", "version": "ut-9.9"}))

    assert stored(db, porch)["update"]["state"] == "sent"


def test_a_failure_without_a_reason_says_it_did_not_install(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db, update=an_update("installing"))
    said_at = now()

    handle(
        app,
        up(
            porch.device_id,
            "update-status",
            {"state": "failed", "version": "ut-2.0", "error": ""},
            said_at=said_at,
        ),
    )

    update = stored(db, porch)["update"]
    assert (update["state"], update["error"], update["finishedAt"]) == (
        "failed",
        "The update did not install",
        said_at,
    )


# faces-status: the doorbell's verdict on each photo


def a_person_with_photos(db: Database[dict[str, Any]], porch: Porch, *photo_ids: str) -> None:
    at = now()
    db["people"].insert_one(
        {
            "device": porch.id,
            "personId": "p_verdicts1",
            "name": "Dana",
            "addedBy": ObjectId(),
            "photos": [
                {"photoId": photo, "bytes": 10, "state": "pending", "error": None, "addedAt": at}
                for photo in photo_ids
            ],
            "createdAt": at,
            "updatedAt": at,
            "__v": 1,
        }
    )


def test_each_photos_verdict_is_stored_and_the_list_applied(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db, facesRevision=5, faces={"model": "m", "revision": 4, "reportedAt": now()})
    a_person_with_photos(db, porch, "f_good00001", "f_noface001", "f_odd000001")
    verdicts = {
        "revision": 5,
        "photos": [
            {"id": "f_good00001", "ok": True},
            {"id": "f_noface001", "ok": False, "error": "no face"},
            {"id": "f_odd000001", "ok": False, "error": "the cat sat on it"},
            {"id": "f_deleted01", "ok": True},
            "not a photo",
        ],
    }

    handle(app, up(porch.device_id, "faces-status", verdicts))

    person = db["people"].find_one({"device": porch.id})
    assert person is not None
    assert [(p["state"], p["error"]) for p in person["photos"]] == [
        ("ok", None),
        ("failed", "no face"),
        ("failed", "could not download"),
    ]
    assert stored(db, porch)["faces"]["revision"] == 5
    assert parts.news.frames("faces-changed") == [{"type": "faces-changed", "revision": 5}]


def test_verdicts_for_a_doorbell_whose_hello_said_no_faces_dont_fail(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db, faces=None)

    assert handle(app, up(porch.device_id, "faces-status", {"photos": []})) is Outcome.DONE
    assert stored(db, porch)["faces"] is None
    assert parts.news.frames("faces-changed") == [{"type": "faces-changed"}]


# Wi-Fi, the signal and the call


def test_the_networks_seen_are_passed_on_tidied(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)
    scan = {
        "networks": [
            {"ssid": "Home", "signal": 71.5, "secure": True},
            {"ssid": "Cafe", "signal": 140, "secure": False},
            {"ssid": "", "signal": 10},
            {"ssid": "x" * 33},
            {"ssid": "Odd", "signal": "loud", "secure": None},
            "not a network",
        ]
        + [{"ssid": f"n{i}", "signal": 1} for i in range(40)],
        "current": "Home",
    }

    handle(app, up(porch.device_id, "wifi-networks", scan))

    [seen] = parts.news.frames("wifi-networks")
    assert seen["networks"][:3] == [
        {"ssid": "Home", "signal": 72, "secure": True},
        {"ssid": "Cafe", "signal": 100, "secure": False},
        {"ssid": "Odd", "signal": 0, "secure": True},
    ]
    assert len(seen["networks"]) == 30
    assert seen["current"] == "Home"


def test_how_a_move_goes_is_passed_on_and_logged_once_it_has_gone_one_way(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    porch = a_porch(db)
    caplog.set_level(logging.INFO)

    handle(app, up(porch.device_id, "wifi-status", {"id": "m1", "state": "joining", "ssid": "Home"}))
    handle(
        app,
        up(
            porch.device_id,
            "wifi-status",
            {"id": "m1", "state": "failed", "ssid": "Home", "error": "wrong password"},
        ),
    )
    handle(app, up(porch.device_id, "wifi-status", {"id": 7, "state": "connected"}))
    handle(app, up(porch.device_id, "wifi-status", {"id": "m1", "state": "thinking"}))

    assert [frame["state"] for frame in parts.news.frames("wifi-status")] == ["joining", "failed"]
    assert parts.news.frames("wifi-status")[1] == {
        "type": "wifi-status",
        "id": "m1",
        "state": "failed",
        "ssid": "Home",
        "previous": None,
        "error": "wrong password",
    }
    assert f'Wi-Fi: {porch.device_id} failed "Home" - wrong password' in caplog.text
    assert "joining" not in caplog.text


def test_the_signal_goes_to_node_and_a_reading_that_isnt_one_goes_nowhere(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)

    for reading in (
        {"rssi": -61, "ssid": "Home"},
        {"rssi": None, "ssid": "é" * 17},
        {"rssi": 5},
        {"rssi": True},
        {"ssid": "Home"},
    ):
        handle(app, up(porch.device_id, "link", reading))

    assert parts.orders.given == [
        LinkReading(doorbell=porch.id, rssi=-61, ssid="Home"),
        LinkReading(doorbell=porch.id, rssi=None, ssid=None),
    ]


def test_the_signal_is_kept_for_screens_that_open_and_told_to_those_open_now_every_five_seconds_at_most(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts, monkeypatch: pytest.MonkeyPatch
) -> None:
    porch = a_porch(db)
    moment = [1000.0]
    monkeypatch.setattr("porchlight.doorbells._presence.clock", lambda: moment[0])

    handle(app, up(porch.device_id, "link", {"rssi": -61.5, "ssid": "Home"}))
    moment[0] += 4.9
    handle(app, up(porch.device_id, "link", {"rssi": -70, "ssid": "Home"}))
    moment[0] += 0.1
    handle(app, up(porch.device_id, "link", {"rssi": None}))

    assert parts.news.frames("link") == [
        {"type": "link", "rssi": -61, "ssid": "Home"},
        {"type": "link", "rssi": None, "ssid": None},
    ]
    assert len(parts.orders.given) == 3, "Node hears every one, and throttles its own"
    assert call(app, lambda: doorbells.link_of(r_of(app), porch.id)) == (None, None)
    moment[0] += 5
    handle(app, up(porch.device_id, "link", {"rssi": -52, "ssid": "Home"}))
    assert call(app, lambda: doorbells.link_of(r_of(app), porch.id)) == (-52, "Home")


def test_a_connection_changing_is_told_to_the_screens_and_drops_the_old_signal(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db, connected=False)
    at = now() - timedelta(seconds=30)
    handle(app, up(porch.device_id, "link", {"rssi": -61, "ssid": "Home"}))

    handle(app, presence(porch.device_id, True, version=3, at=at))

    assert parts.news.frames("presence") == [{"type": "presence", "connected": True}]
    assert call(app, lambda: doorbells.link_of(r_of(app), porch.id)) == (None, None)
    # Said again, nothing changed: nothing to tell.
    handle(app, presence(porch.device_id, True, version=4, at=at + timedelta(seconds=1)))
    assert len(parts.news.frames("presence")) == 1


def test_a_doorbell_going_away_takes_the_talk_turn_with_it(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(
        db, connected=True, presence={"via": "iot", "version": 1, "at": now() - timedelta(minutes=5)}
    )
    r = r_of(app)
    turn = {"user_id": str(ObjectId()), "identity": "viewer-" + "a" * 18, "since": 1.0, "until": 4e9}
    call(app, lambda: r.state.write(f"talk:{porch.id}", json.dumps(turn), lasting=timedelta(minutes=1)))

    handle(app, presence(porch.device_id, False, version=2, at=now() - timedelta(seconds=30)))

    assert parts.news.frames("presence") == [{"type": "presence", "connected": False}]
    assert parts.news.frames("talk-floor") == [{"type": "talk-floor", "userId": None}]
    assert call(app, lambda: r.state.read(f"talk:{porch.id}")) is None


def test_the_calls_state_goes_to_node(app: TestClient, db: Database[dict[str, Any]], parts: Parts) -> None:
    porch = a_porch(db)

    handle(app, up(porch.device_id, "call-status", {"state": "live", "session": "s-1"}))
    handle(app, up(porch.device_id, "call-status", {"state": "ended", "session": "x" * 65}))
    handle(app, up(porch.device_id, "call-status", {"state": "ringing"}))

    assert parts.orders.given == [
        CallStatus(doorbell=porch.id, state="live", session="s-1"),
        CallStatus(doorbell=porch.id, state="ended", session=None),
    ]


def test_the_new_orders_go_on_the_channel_as_node_reads_them() -> None:
    doorbell = ObjectId()

    assert order_message(DoorbellPresence(doorbell=doorbell, connected=False)) == {
        "order": "doorbell-presence",
        "doorbell": str(doorbell),
        "connected": False,
    }
    assert order_message(LinkReading(doorbell=doorbell, rssi=-61.0, ssid=None)) == {
        "order": "link",
        "doorbell": str(doorbell),
        "rssi": -61,
        "ssid": None,
    }
    assert order_message(LinkReading(doorbell=doorbell, rssi=-61.5, ssid="Home"))["rssi"] == -61.5
    assert order_message(CallStatus(doorbell=doorbell, state="down", session=None)) == {
        "order": "call-status",
        "doorbell": str(doorbell),
        "state": "down",
        "session": None,
    }


# Presence: IoT Core's connect and disconnect events


def test_a_connect_is_stored_and_node_is_told(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    porch = a_porch(db, connected=False)
    at = now() - timedelta(seconds=1)
    caplog.set_level(logging.INFO)

    assert handle(app, presence(porch.device_id, True, version=3, at=at)) is Outcome.DONE

    doorbell = stored(db, porch)
    assert doorbell["connected"] is True
    assert doorbell["presence"] == {"via": "iot", "version": 3, "at": at}
    assert list(doorbell["presence"]) == ["via", "version", "at"]
    assert doorbell["lastContactAt"] == at
    assert parts.orders.given == [DoorbellPresence(doorbell=porch.id, connected=True)]
    assert f"Presence: {porch.device_id} connected" in caplog.text


def test_a_disconnect_younger_than_the_settle_is_put_back_for_the_rest_of_it(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db, connected=True)
    at = now()
    queue = MemoryQueue()
    inbox = Inbox(r_of(app), queue, clock=lambda: at + timedelta(seconds=1.5))
    message = presence(porch.device_id, False, version=3, at=at)

    assert call(app, lambda: inbox.handle(message)) is Outcome.KEEP
    assert queue.postponed == [(message, 4)]
    assert stored(db, porch)["connected"] is True


def test_the_old_connections_disconnect_landing_after_the_new_connect_is_stale(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db, connected=False)
    at = now() - timedelta(seconds=30)

    handle(app, presence(porch.device_id, True, version=5, at=at))
    # The old connection's end, later in time but a lower version.
    handle(app, presence(porch.device_id, False, version=4, at=at + timedelta(seconds=2)))

    assert stored(db, porch)["connected"] is True
    assert parts.orders.given == [DoorbellPresence(doorbell=porch.id, connected=True)]


def test_the_same_connection_ending_wins_and_a_duplicate_changes_nothing(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    porch = a_porch(db, connected=False)
    at = now() - timedelta(seconds=30)
    caplog.set_level(logging.INFO)

    handle(app, presence(porch.device_id, True, version=5, at=at))
    handle(
        app,
        presence(
            porch.device_id, False, version=5, at=at + timedelta(seconds=10), reason="MQTT_KEEP_ALIVE_TIMEOUT"
        ),
    )
    handle(app, presence(porch.device_id, False, version=5, at=at + timedelta(seconds=10)))

    assert stored(db, porch)["connected"] is False
    assert parts.orders.given == [
        DoorbellPresence(doorbell=porch.id, connected=True),
        DoorbellPresence(doorbell=porch.id, connected=False),
    ]
    assert f"Presence: {porch.device_id} disconnected (MQTT_KEEP_ALIVE_TIMEOUT)" in caplog.text


def test_far_apart_in_time_the_time_decides(app: TestClient, db: Database[dict[str, Any]]) -> None:
    yesterday = now() - timedelta(days=1)
    porch = a_porch(db, connected=False, presence={"via": "iot", "version": 40, "at": yesterday})

    # Back after hours away: the counter started again from 0.
    handle(app, presence(porch.device_id, True, version=0, at=now() - timedelta(seconds=10)))

    assert stored(db, porch)["connected"] is True


def test_presence_for_what_isnt_a_doorbell_or_isnt_an_event_is_dropped(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db)
    old = now() - timedelta(minutes=1)
    bad = json.loads(presence(porch.device_id, True, version=1, at=old).body)
    bad["payload"] = base64.b64encode(
        json.dumps({"versionNumber": 1.5, "timestamp": millis(old)}).encode()
    ).decode()

    assert handle(app, presence("iotconsole-123", True, version=1, at=old)) is Outcome.DROP
    assert handle(app, Message(body=json.dumps(bad), receipt="r")) is Outcome.DROP


# The update round


@pytest.fixture
def release(db: Database[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    at = now()
    document: dict[str, Any] = {
        "version": f"ut-{secrets.token_hex(5)}",
        "notes": "",
        "bytes": 2048,
        "sha256": secrets.token_hex(32),
        "status": "published",
        "publishedAt": at,
        "createdAt": at,
        "updatedAt": at,
        "__v": 0,
    }
    db["releases"].insert_one(document)
    yield document
    db["releases"].delete_one({"_id": document["_id"]})


@dataclass
class FakeBundles:
    async def upload_grant(self, version: str, size: int) -> Any:
        raise AssertionError("not asked")

    async def size(self, version: str) -> int | None:
        return None

    async def download_link(self, version: str) -> str:
        return f"https://bucket.example/releases/{version}.raucb?for=2h"


def run_round(app: TestClient, at: datetime) -> None:
    call(app, lambda: update_round(r_of(app), FakeBundles(), at=at))


def zone_at(hour: int, at: datetime) -> str:
    """A time zone whose clock says `hour` at `at` (Etc/GMT-9 is nine hours
    ahead of UTC: the sign is POSIX's, the other way round)."""
    ahead = (hour - at.astimezone(UTC).hour) % 24
    ahead = ahead - 24 if ahead > 14 else ahead
    return "Etc/GMT" if ahead == 0 else f"Etc/GMT{'-' if ahead > 0 else '+'}{abs(ahead)}"


def ready(db: Database[dict[str, Any]], at: datetime, **fields: Any) -> Porch:
    """Online on IoT Core, able to update itself, where it is 3 a.m. at `at`."""
    values: dict[str, Any] = {
        "connected": True,
        "presence": {"via": "iot", "version": 1, "at": now()},
        "firmware": {
            "version": RUNNING,
            "updater": True,
            "wifi": True,
            "kvsCall": False,
            "reportedAt": now(),
        },
        "autoUpdate": True,
        "timeZone": zone_at(3, at),
        "update": None,
        **fields,
    }
    return a_porch(db, **values)


def test_a_trial_past_the_window_is_done(app: TestClient, db: Database[dict[str, Any]], parts: Parts) -> None:
    porch = a_porch(db, update=an_update("trial", ago=timedelta(minutes=11)))
    recent = a_porch(db, update=an_update("trial", ago=timedelta(minutes=9)))

    run_round(app, now())

    assert stored(db, porch)["update"]["state"] == "done"
    assert stored(db, porch)["update"]["finishedAt"] is not None
    assert stored(db, recent)["update"]["state"] == "trial"
    assert any(doorbell == porch.id for doorbell, frame in parts.news.told if frame["type"] == "software")


def test_an_update_gone_quiet_fails_saying_how(app: TestClient, db: Database[dict[str, Any]]) -> None:
    rebooted = a_porch(db, update=an_update("rebooting", ago=timedelta(minutes=46)))
    silent = a_porch(db, update=an_update("downloading", ago=timedelta(minutes=46)))
    busy = a_porch(db, update=an_update("downloading", ago=timedelta(minutes=44)))

    run_round(app, now())

    assert stored(db, rebooted)["update"]["error"] == RESTARTED
    assert stored(db, silent)["update"]["error"] == STOPPED_REPORTING
    assert stored(db, busy)["update"]["state"] == "downloading"


def test_the_latest_release_is_offered_in_the_doorbells_3am(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts, release: dict[str, Any]
) -> None:
    at = now()
    due = ready(db, at)
    afternoon = ready(db, at, timeZone=zone_at(15, at))

    run_round(app, at)

    [offered] = parts.link.to(due.device_id)
    assert (offered["type"], offered["version"]) == ("update", release["version"])
    assert stored(db, due)["update"]["state"] == "sent"
    assert parts.link.to(afternoon.device_id) == []


def test_the_hour_is_the_doorbells_and_utcs_without_a_zone_it_knows() -> None:
    at = datetime(2026, 12, 29, 18, 30, tzinfo=UTC)

    assert local_hour("Asia/Tokyo", at) == 3
    assert local_hour("America/New_York", at) == 13
    for unknown in (None, "", "Mars/Olympus_Mons", "../etc/passwd", "America"):
        assert local_hour(unknown, at) == 18, unknown


def test_tonight_skips_who_shouldnt_be_offered_it(
    app: TestClient, db: Database[dict[str, Any]], parts: Parts, release: dict[str, Any]
) -> None:
    version = release["version"]
    at = now()
    failed_lately = an_update("failed", version, ago=timedelta(hours=2))
    failed_lately["finishedAt"] = at - timedelta(hours=2)
    failed_long_ago = an_update("failed", version, ago=timedelta(hours=21))
    failed_long_ago["finishedAt"] = at - timedelta(hours=21)
    skipped = [
        ready(db, at, autoUpdate=False),
        ready(db, at, failedVersion=version),
        ready(db, at, firmware={"version": version, "updater": True, "reportedAt": now()}),
        ready(db, at, update=an_update("downloading", "ut-0.1")),
        ready(db, at, update=failed_lately),
        ready(db, at, presence={"via": "ws", "at": now()}),
    ]
    retried = ready(db, at, update=failed_long_ago)

    run_round(app, at)

    for porch in skipped:
        assert parts.link.to(porch.device_id) == [], porch
    assert [m["type"] for m in parts.link.to(retried.device_id)] == ["update"]


def test_the_round_runs_once_however_many_copies(app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import porchlight.updates._round as round_module

    ran: list[datetime] = []

    async def counted(r: object, store: object, *, at: datetime) -> None:
        ran.append(at)

    monkeypatch.setattr(round_module, "update_round", counted)
    r = r_of(app)
    taken = iter([True, False])

    async def lease(name: str, *, lasting: timedelta) -> bool:
        assert (name, lasting) == ("update-round", timedelta(minutes=4))
        return next(taken)

    monkeypatch.setattr(r.leases, "claim", lease)

    call(app, lambda: round_module.round_if_ours(r))
    call(app, lambda: round_module.round_if_ours(r))

    assert len(ran) == 1


# The doorbell's certificate


@dataclass
class FakeIdentities:
    calls: list[str] = field(default_factory=list[str])
    refuse: str | None = None
    unreachable: bool = False
    attach_fails: bool = False
    retire_all_fails: bool = False

    async def sign(self, csr: str) -> Certificate:
        self.calls.append("sign")
        if self.refuse:
            raise SigningRefused(self.refuse)
        if self.unreachable:
            raise ConnectionError("IoT Core can't be reached")
        return Certificate(
            certificate_id="c0ffee1234567890",
            arn=f"arn:aws:iot:eu-west-1:{EXAMPLE_ACCOUNT}:cert/c0ffee1234567890",
            pem="-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
        )

    async def attach(self, thing_name: str, certificate_arn: str, policy: str) -> None:
        self.calls.append(f"attach {thing_name} {policy}")
        if self.attach_fails:
            raise ConnectionError("IoT Core can't be reached")

    async def retire(self, certificate_arn: str, thing_name: str) -> None:
        self.calls.append(f"retire {certificate_arn.rsplit('/', 1)[-1]}")

    async def retire_all(self, thing_name: str, *, keep: str | None = None) -> int:
        self.calls.append(f"retire others of {thing_name}, keeping {(keep or '').rsplit('/', 1)[-1]}")
        if self.retire_all_fails:
            raise ConnectionError("IoT Core can't be reached")
        return 2


@dataclass
class FakeVideo:
    made: list[str] = field(default_factory=list[str])

    async def ensure(self, device_id: str) -> dict[str, str]:
        self.made.append(device_id)
        arn = f"arn:aws:kinesisvideo:eu-west-1:{EXAMPLE_ACCOUNT}"
        return {
            "channelArn": f"{arn}:channel/porchlight-{device_id}/1",
            "streamArn": f"{arn}:stream/porchlight-{device_id}/1",
        }

    async def delete(self, device_id: str) -> None:
        return None


@pytest.fixture
def identities(app: TestClient) -> FakeIdentities:
    fake = FakeIdentities()
    cast(FastAPI, app.app).dependency_overrides[doorbells.identities] = lambda: fake
    return fake


@pytest.fixture
def video(app: TestClient) -> FakeVideo:
    fake = FakeVideo()
    cast(FastAPI, app.app).dependency_overrides[liveview.video] = lambda: fake
    return fake


def a_signing_request() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "porchlight-doorbell")])
    request = x509.CertificateSigningRequestBuilder().subject_name(name).sign(key, hashes.SHA256())
    return request.public_bytes(serialization.Encoding.PEM).decode()


def ask_certificate(app: TestClient, porch: Porch, csr: object = None, *, path_id: str | None = None):
    return app.post(
        f"/api/devices/{path_id or porch.device_id}/iot-certificate",
        json={"csr": a_signing_request() if csr is None else csr},
        headers=porch.credential,
    )


def test_a_doorbell_is_issued_its_certificate_and_the_old_ones_go_after(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db)

    answer = ask_certificate(app, porch)
    settle(app)

    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "certificate": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
        "endpoint": "iot.example",
    }
    assert identities.calls == [
        "sign",
        f"attach {porch.device_id} porchlight-test",
        f"retire others of {porch.device_id}, keeping c0ffee1234567890",
    ]
    doorbell = stored(db, porch)
    assert doorbell["iotCertificateId"] == "c0ffee1234567890"
    assert doorbell["iotCertificateIssuedAt"] is not None
    assert video.made == [porch.device_id]
    assert list(doorbell["video"]) == ["channelArn", "streamArn"]


def test_a_doorbell_with_its_video_made_doesnt_have_it_made_again(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db, video={"channelArn": "arn:channel", "streamArn": "arn:stream"})

    assert ask_certificate(app, porch).status_code == 200
    settle(app)

    assert video.made == []


def test_a_second_certificate_within_ten_minutes_is_429_with_how_long(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db, iotCertificateIssuedAt=now() - timedelta(minutes=4))

    answer = ask_certificate(app, porch)

    assert (answer.status_code, answer.json()) == (429, {"error": TOO_SOON})
    assert 355 <= int(answer.headers["Retry-After"]) <= 360
    assert identities.calls == []


def test_a_request_that_isnt_a_signing_request_is_400(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db)

    for csr in (
        "not a real request",
        7,
        "-----BEGIN CERTIFICATE REQUEST-----\n" + "A" * 4100 + "\n-----END CERTIFICATE REQUEST-----",
    ):
        answer = ask_certificate(app, porch, csr)
        assert (answer.status_code, answer.json()) == (400, {"error": NOT_A_REQUEST})
    assert identities.calls == []


def test_a_request_iot_core_refuses_is_400_and_the_doorbell_may_ask_again(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db)
    identities.refuse = "The certificate signing request is not valid"

    answer = ask_certificate(app, porch)

    assert (answer.status_code, answer.json()) == (
        400,
        {"error": "The signing request was refused: The certificate signing request is not valid"},
    )
    assert stored(db, porch).get("iotCertificateIssuedAt") is None


def test_our_failure_is_503_and_doesnt_count_against_the_doorbell(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db)
    identities.unreachable = True

    first, second = ask_certificate(app, porch), ask_certificate(app, porch)

    assert (first.status_code, second.status_code) == (503, 503)
    assert first.json() == {"error": "A certificate cannot be issued right now; ask again later"}
    assert stored(db, porch).get("iotCertificateIssuedAt") is None


def test_a_certificate_that_couldnt_be_attached_is_retired_at_once(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db)
    identities.attach_fails = True

    assert ask_certificate(app, porch).status_code == 503
    assert identities.calls[-1] == "retire c0ffee1234567890"
    assert stored(db, porch).get("iotCertificateId") is None
    assert stored(db, porch).get("iotCertificateIssuedAt") is None


def test_the_old_ones_failing_to_go_doesnt_cost_the_doorbell_its_new_one(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch = a_porch(db)
    identities.retire_all_fails = True

    answer = ask_certificate(app, porch)

    assert answer.status_code == 200
    assert stored(db, porch)["iotCertificateId"] == "c0ffee1234567890"


def test_another_doorbells_credential_is_403_and_none_is_401(
    app: TestClient, db: Database[dict[str, Any]], identities: FakeIdentities, video: FakeVideo
) -> None:
    porch, theirs = a_porch(db), a_porch(db)

    answer = ask_certificate(app, porch, path_id=theirs.device_id)
    nobody = app.post(f"/api/devices/{porch.device_id}/iot-certificate", json={"csr": "x"})

    assert (answer.status_code, answer.json()) == (
        403,
        {"error": "Credential does not match the device in the path"},
    )
    assert nobody.status_code == 401
    assert identities.calls == []


def test_without_iot_core_the_answer_is_503(
    mongodb_uri: str, network: FakeNetwork, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db)
    with running(settings(mongodb_uri), network, None) as client:
        answer = client.post(
            f"/api/devices/{porch.device_id}/iot-certificate", json={"csr": "x"}, headers=porch.credential
        )

    assert (answer.status_code, answer.json()) == (503, {"error": NO_IOT})


# /self


def test_a_doorbell_reads_its_six_fields_with_the_contact_just_noted(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    provisioned = now() - timedelta(days=3)
    porch = a_porch(
        db, provisionedAt=provisioned, shareCode="SECRET1", lastContactAt=now() - timedelta(hours=1)
    )

    answer = app.get(f"/api/devices/{porch.device_id}/self", headers=porch.credential)

    assert answer.status_code == 200, answer.text
    record = answer.json()["device"]
    assert list(record) == ["deviceId", "name", "location", "sensitivity", "provisionedAt", "lastContactAt"]
    assert (record["deviceId"], record["location"], record["sensitivity"]) == (
        porch.device_id,
        "",
        "standard",
    )
    assert record["lastContactAt"] > (now() - timedelta(minutes=1)).isoformat()[:19]


def test_self_takes_the_doorbells_own_credential(app: TestClient, db: Database[dict[str, Any]]) -> None:
    porch, theirs = a_porch(db), a_porch(db)

    assert app.get(f"/api/devices/{theirs.device_id}/self", headers=porch.credential).status_code == 403
    assert app.get(f"/api/devices/{porch.device_id}/self").status_code == 401
    # The path is checked after the credential: a stranger learns nothing.
    assert (
        app.get(
            f"/api/devices/{theirs.device_id}/self", headers={"Authorization": "Bearer pl_x_y"}
        ).status_code
        == 401
    )
    assert stored(db, theirs).get("lastContactAt") is None


# Settings and the worker


def test_half_a_link_to_the_doorbells_is_refused() -> None:
    with pytest.raises(ValidationError, match="DEVICE_INBOX_URL takes IOT_DATA_ENDPOINT"):
        settings("mongodb://127.0.0.1/x", device_inbox_url="http://sqs.example/queue")
    with pytest.raises(ValidationError, match="IOT_DEVICE_POLICY takes IOT_DATA_ENDPOINT"):
        settings("mongodb://127.0.0.1/x", iot_device_policy="porchlight-test")


def test_the_worker_reads_the_inbox_until_told_to_stop(
    mongodb_uri: str, db: Database[dict[str, Any]], parts: Parts
) -> None:
    porch = a_porch(db)
    stop = threading.Event()
    queue = MemoryQueue(
        batches=[
            [up(porch.device_id, "event", {"eventId": "evt-w", "kind": "ring", "at": now().isoformat()})]
        ]
    )
    queue.drained = stop.set
    worker_settings = settings(
        mongodb_uri, iot_data_endpoint="https://iot.example", device_inbox_url="http://sqs.example/inbox"
    )

    asyncio.run(
        worker.work(worker_settings, stop, queue=queue, news=parts.news, orders=parts.orders, link=parts.link)
    )

    assert len(queue.deleted) == 1
    assert [ack["ok"] for ack in parts.link.to(porch.device_id)] == [True]


def test_the_worker_stops_when_the_inbox_stops_on_its_own(
    mongodb_uri: str, monkeypatch: pytest.MonkeyPatch, parts: Parts
) -> None:
    async def broken(self: Inbox, stopping: asyncio.Event) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(Inbox, "read", broken)
    worker_settings = settings(
        mongodb_uri, iot_data_endpoint="https://iot.example", device_inbox_url="http://sqs.example/inbox"
    )

    with pytest.raises(RuntimeError, match="a bug"):
        asyncio.run(
            worker.work(
                worker_settings,
                threading.Event(),
                queue=MemoryQueue(),
                news=parts.news,
                orders=parts.orders,
                link=parts.link,
            )
        )
