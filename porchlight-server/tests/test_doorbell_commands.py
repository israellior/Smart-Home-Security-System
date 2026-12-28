"""Update now and Wi-Fi, in-process, with a real database.

The contract tests pin what Node answers. These add what they can't see from
outside: the stored update (Node's rollout reads and moves it every five
minutes), what the doorbell is sent and what the screens are told, the
JavaScript edges of a network's name and password, a password never stored
or logged, and a doorbell that can't be reached.
"""

import asyncio
import json
import logging
import secrets
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo import AsyncMongoClient
from pymongo.database import Database

from porchlight.doorbells._wifi import BAD_PASSWORD, CHOOSE, UNREACHABLE, UNSUPPORTED
from porchlight.doorbells._wifi import OFFLINE as WIFI_OFFLINE
from porchlight.shared.database import js_time, now
from porchlight.shared.doorbell_link import FAILED, OFFLINE, Delivery
from porchlight.updates._bundles import Grant
from porchlight.updates._rollout import Rollout
from porchlight.updates._routes import bundles
from porchlight.updates._update_now import BUSY, NO_RELEASE, NO_UPDATER, NOT_CONFIGURED, UP_TO_DATE
from porchlight.updates._update_now import OFFLINE as UPDATE_OFFLINE
from tests.helpers import (
    FakeNetwork,
    HeardNews,
    Porch,
    RecordingLink,
    SignedInAs,
    a_person,
    a_porch,
    running,
    settings,
)

RUNNING = "ut-1.0"
"""What the doorbells here run before an update."""

UPDATE_FIELDS = [
    "state",
    "version",
    "fromVersion",
    "error",
    "progress",
    "startedAt",
    "changedAt",
    "finishedAt",
]
"""Node's updateSchema, in its order (observed on the bench)."""

PASSWORD = "correct horse battery"  # noqa: S105  # only ever this test's


@dataclass
class FakeBundles:
    """The bucket's releases/, as far as Update now needs it."""

    async def upload_grant(self, version: str, size: int) -> Grant:
        return Grant(url=f"https://bucket.example/releases/{version}.raucb?put={size}")

    async def size(self, version: str) -> int | None:
        return None

    async def download_link(self, version: str) -> str:
        return f"https://bucket.example/releases/{version}.raucb?for=2h"


class FailingLink(RecordingLink):
    """IoT Core refusing every publish, as an expired role or a missing permission would."""

    async def send(self, device_id: str | None, message: Mapping[str, Any], *, online: bool) -> Delivery:
        result = await super().send(device_id, message, online=online)
        return FAILED if result.sent else result


@pytest.fixture
def commands_api(
    mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, news: HeardNews, link: RecordingLink
) -> Iterator[TestClient]:
    """The api with live news heard in memory, the bundles in memory, and what
    it tells the doorbells recorded."""
    with running(settings(mongodb_uri), network, signed_in, news=news, link=link) as client:
        cast(FastAPI, client.app).dependency_overrides[bundles] = FakeBundles
        yield client


@pytest.fixture
def release(db: Database[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """A release published now, so the latest; gone afterwards, so no other
    test finds it newer than its own."""
    at = now()
    document: dict[str, Any] = {
        "version": f"ut-{secrets.token_hex(5)}",
        "notes": "Clearer Wi-Fi signal",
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


def firmware(**changes: Any) -> dict[str, Any]:
    """What a doorbell's hello says, as Node stores it."""
    return {
        "version": RUNNING,
        "updater": True,
        "wifi": True,
        "kvsCall": False,
        "reportedAt": now() - timedelta(minutes=1),
        **changes,
    }


def owned(
    db: Database[dict[str, Any]], signed_in: SignedInAs, *, role: str = "owner", **fields: Any
) -> Porch:
    porch = a_porch(db, **fields)
    a_person(db, porch, user_id=signed_in.caller.user_id, role=role)
    return porch


def online(
    db: Database[dict[str, Any]], signed_in: SignedInAs, *, role: str = "owner", **fields: Any
) -> Porch:
    """A doorbell on IoT Core now, whose hello said it can update and change networks."""
    values: dict[str, Any] = {
        "connected": True,
        "presence": {"via": "iot", "version": 1, "at": now()},
        "firmware": firmware(),
        "autoUpdate": True,
        "update": None,
        "failedVersion": None,
        **fields,
    }
    return owned(db, signed_in, role=role, **values)


def stored(db: Database[dict[str, Any]], porch: Porch) -> dict[str, Any]:
    found = db["devices"].find_one({"_id": porch.id})
    assert found is not None
    return found


def update_now(api: TestClient, porch: Porch):
    return api.post(f"/api/devices/{porch.id}/update")


def an_update(state: str, version: str = "ut-0.9") -> dict[str, Any]:
    at = now() - timedelta(minutes=5)
    finished = at if state in ("done", "failed", "rolled-back") else None
    return {
        "state": state,
        "version": version,
        "fromVersion": RUNNING,
        "error": None,
        "progress": None,
        "startedAt": at,
        "changedAt": at,
        "finishedAt": finished,
    }


# Update now


def test_update_now_sends_the_doorbell_the_latest_release(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    link: RecordingLink,
    release: dict[str, Any],
) -> None:
    porch = online(db, signed_in)

    answer = update_now(commands_api, porch)

    assert answer.status_code == 202, answer.text
    started = answer.json()["update"]
    assert list(started) == UPDATE_FIELDS
    assert (started["state"], started["version"], started["fromVersion"]) == (
        "sent",
        release["version"],
        RUNNING,
    )
    assert started["startedAt"] == started["changedAt"]
    assert (started["error"], started["progress"], started["finishedAt"]) == (None, None, None)
    assert link.published == [
        (
            f"porchlight/{porch.device_id}/down/update",
            {
                "type": "update",
                "version": release["version"],
                "url": f"https://bucket.example/releases/{release['version']}.raucb?for=2h",
                "bytes": 2048,
                "sha256": release["sha256"],
            },
        )
    ]


def test_the_update_is_stored_as_node_stores_it(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, release: dict[str, Any]
) -> None:
    porch = online(db, signed_in)
    before = stored(db, porch)

    started = update_now(commands_api, porch).json()["update"]

    after = stored(db, porch)
    assert list(after["update"]) == UPDATE_FIELDS
    assert isinstance(after["update"]["startedAt"], datetime)
    assert js_time(after["update"]["startedAt"]) == started["startedAt"]
    assert after["updatedAt"] == after["update"]["startedAt"]
    assert after["__v"] == before["__v"]
    assert after["firmware"] == before["firmware"]


def test_the_screens_are_told_with_everything_the_app_shows(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    news: HeardNews,
    release: dict[str, Any],
) -> None:
    porch = online(db, signed_in, failedVersion="ut-0.8")

    started = update_now(commands_api, porch).json()["update"]

    assert [doorbell for doorbell, _ in news.told] == [porch.id]
    frame = news.frames("software")[0]
    assert list(frame) == ["type", "firmware", "update", "failedVersion", "autoUpdate"]
    assert frame["update"] == started
    assert frame["firmware"]["version"] == RUNNING
    assert frame["firmware"]["reportedAt"] == js_time(stored(db, porch)["firmware"]["reportedAt"])
    assert (frame["failedVersion"], frame["autoUpdate"]) == ("ut-0.8", True)


@pytest.mark.parametrize("state", ["sent", "downloading", "installing", "rebooting", "trial"])
def test_an_update_under_way_or_on_trial_is_never_replaced(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    link: RecordingLink,
    news: HeardNews,
    release: dict[str, Any],
    state: str,
) -> None:
    porch = online(db, signed_in, update=an_update(state))
    before = stored(db, porch)["update"]

    answer = update_now(commands_api, porch)

    assert (answer.status_code, answer.json()) == (409, {"error": BUSY})
    assert stored(db, porch)["update"] == before
    assert link.published == []
    assert news.told == []


@pytest.mark.parametrize("state", ["done", "failed", "rolled-back"])
def test_after_one_finishes_another_may_start(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    release: dict[str, Any],
    state: str,
) -> None:
    """Rolled back included: Update now is how a release that rolled back is tried again by hand."""
    porch = online(db, signed_in, update=an_update(state, version=release["version"]))

    answer = update_now(commands_api, porch)

    assert answer.status_code == 202, answer.text
    assert stored(db, porch)["update"]["state"] == "sent"


def test_a_doorbell_already_on_it_is_up_to_date_even_offline(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, release: dict[str, Any]
) -> None:
    """Node checks the version first."""
    porch = owned(db, signed_in, firmware=firmware(version=release["version"]))

    answer = update_now(commands_api, porch)

    assert (answer.status_code, answer.json()) == (409, {"error": UP_TO_DATE})


@pytest.mark.parametrize(
    "fields",
    [
        {"connected": False},
        {"presence": {"via": "ws", "at": datetime.now(UTC)}},
        {"presence": None},
    ],
    ids=["disconnected", "connected-by-the-old-socket", "never-on-iot-core"],
)
def test_a_doorbell_that_is_away_is_offline(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    link: RecordingLink,
    release: dict[str, Any],
    fields: dict[str, Any],
) -> None:
    porch = online(db, signed_in, **fields)

    answer = update_now(commands_api, porch)

    assert (answer.status_code, answer.json()) == (409, {"error": UPDATE_OFFLINE})
    assert stored(db, porch)["update"] is None
    assert link.published == []


@pytest.mark.parametrize(
    "hello",
    [firmware(updater=False), {"version": RUNNING}, None],
    ids=["no-updater", "said-nothing", "no-hello"],
)
def test_a_doorbell_that_cant_update_itself_is_never_sent_one(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    link: RecordingLink,
    release: dict[str, Any],
    hello: dict[str, Any] | None,
) -> None:
    porch = online(db, signed_in, firmware=hello)

    answer = update_now(commands_api, porch)

    assert (answer.status_code, answer.json()) == (409, {"error": NO_UPDATER})
    assert link.published == []


def test_nothing_published_yet_is_404(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = online(db, signed_in)
    published = list(db["releases"].find({"status": "published"}))
    db["releases"].update_many({"status": "published"}, {"$set": {"status": "uploading"}})
    try:
        answer = update_now(commands_api, porch)
    finally:
        for document in published:
            db["releases"].update_one({"_id": document["_id"]}, {"$set": {"status": "published"}})

    assert (answer.status_code, answer.json()) == (404, {"error": NO_RELEASE})


def test_without_a_bucket_updates_are_not_configured(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, release: dict[str, Any]
) -> None:
    porch = online(db, signed_in)
    cast(FastAPI, commands_api.app).dependency_overrides[bundles] = lambda: None

    answer = update_now(commands_api, porch)

    assert (answer.status_code, answer.json()) == (503, {"error": NOT_CONFIGURED})
    assert stored(db, porch)["update"] is None


def test_one_that_cant_be_reached_is_shown_as_failed(
    mongodb_uri: str,
    network: FakeNetwork,
    signed_in: SignedInAs,
    news: HeardNews,
    db: Database[dict[str, Any]],
    release: dict[str, Any],
) -> None:
    porch = online(db, signed_in)
    with running(settings(mongodb_uri), network, signed_in, news=news, link=FailingLink()) as api:
        cast(FastAPI, api.app).dependency_overrides[bundles] = FakeBundles
        answer = update_now(api, porch)

    assert (answer.status_code, answer.json()) == (409, {"error": UPDATE_OFFLINE})
    update = stored(db, porch)["update"]
    assert list(update) == UPDATE_FIELDS
    assert (update["state"], update["error"]) == ("failed", "The doorbell could not be reached")
    assert update["finishedAt"] == update["changedAt"]
    assert news.frames("software")[0]["update"]["state"] == "failed"


def test_a_doorbell_made_in_the_app_has_nothing_to_ask(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, release: dict[str, Any]
) -> None:
    doorbell = ObjectId()
    db["devices"].insert_one({"_id": doorbell, "name": "Made in the app", "createdAt": now(), "__v": 0})
    db["memberships"].insert_one({"device": doorbell, "user": signed_in.caller.user_id, "role": "owner"})

    answer = commands_api.post(f"/api/devices/{doorbell}/update")

    assert (answer.status_code, answer.json()) == (409, {"error": UPDATE_OFFLINE})


def test_the_claim_is_in_the_write(
    mongodb_uri: str, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    """Node's tick and Update now at the same moment: only one starts."""
    porch = online(db, signed_in)

    async def at_once() -> list[object]:
        client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongodb_uri, tz_aware=True)
        rollout = Rollout(client.get_default_database())
        try:
            return list(
                await asyncio.gather(
                    *(
                        rollout.start(porch.id, version="ut-2.0", from_version=RUNNING, at=now())
                        for _ in range(5)
                    )
                )
            )
        finally:
            await client.close()

    started = asyncio.run(at_once())

    assert sum(1 for each in started if each is not None) == 1


# Wi-Fi


def scan(api: TestClient, porch: Porch):
    return api.post(f"/api/devices/{porch.id}/wifi/scan")


def join(api: TestClient, porch: Porch, body: object = None, **network: Any):
    """Sent with everything escaped, so a lone surrogate can be sent, as a
    browser's JSON.stringify sends one."""
    sent = json.dumps(body if body is not None else network)
    return api.post(
        f"/api/devices/{porch.id}/wifi", content=sent, headers={"Content-Type": "application/json"}
    )


def test_a_scan_is_asked_of_the_doorbell(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, link: RecordingLink
) -> None:
    porch = online(db, signed_in)

    answer = scan(commands_api, porch)

    assert (answer.status_code, answer.json()) == (202, {"ok": True})
    assert link.published == [(f"porchlight/{porch.device_id}/down/wifi-scan", {"type": "wifi-scan"})]


def test_a_move_is_asked_of_the_doorbell_with_an_id_to_follow_it_by(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, link: RecordingLink
) -> None:
    porch = online(db, signed_in)

    answer = join(commands_api, porch, ssid=" Cafe ", psk=PASSWORD)

    assert answer.status_code == 202, answer.text
    move = answer.json()["id"]
    assert str(uuid.UUID(move)) == move
    assert link.published == [
        (
            f"porchlight/{porch.device_id}/down/wifi-join",
            {"type": "wifi-join", "id": move, "ssid": " Cafe ", "psk": PASSWORD},
        )
    ]


def test_the_password_is_never_stored_or_logged(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    porch = online(db, signed_in)

    with caplog.at_level(logging.DEBUG):
        assert join(commands_api, porch, ssid="Cafe", psk=PASSWORD).status_code == 202

    assert f'Wi-Fi: {porch.device_id} asked to move to "Cafe"' in caplog.text
    assert PASSWORD not in caplog.text
    assert PASSWORD not in str(stored(db, porch))


@pytest.mark.parametrize(
    "wanted",
    [
        {"ssid": "s" * 32, "psk": PASSWORD},
        {"ssid": "€" * 10, "psk": PASSWORD},
        {"ssid": "\ud800" * 10, "psk": PASSWORD},
        {"ssid": "\u200b", "psk": PASSWORD},
        {"ssid": "Home", "psk": "p" * 8},
        {"ssid": "Home", "psk": "p" * 63},
        {"ssid": "Home", "psk": "\U0001f600" * 4},
        {"ssid": "Home", "psk": ""},
        {"ssid": "Home"},
    ],
    ids=[
        "ssid-32-bytes",
        "ssid-30-bytes-in-10-characters",
        "ssid-lone-surrogates-3-bytes-each",
        "ssid-zero-width-space-isnt-whitespace-to-javascript",
        "password-8",
        "password-63",
        "password-8-utf16-units-in-4-emoji",
        "open-network-empty-password",
        "open-network-no-password",
    ],
)
def test_a_network_it_could_join(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, wanted: dict[str, Any]
) -> None:
    porch = online(db, signed_in)

    assert join(commands_api, porch, wanted).status_code == 202


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"psk": PASSWORD}, CHOOSE),
        ({"ssid": "", "psk": PASSWORD}, CHOOSE),
        ({"ssid": "   ", "psk": PASSWORD}, CHOOSE),
        ({"ssid": "\u00a0\ufeff\u2028", "psk": PASSWORD}, CHOOSE),
        ({"ssid": "s" * 33, "psk": PASSWORD}, CHOOSE),
        ({"ssid": "€" * 11, "psk": PASSWORD}, CHOOSE),
        ({"ssid": "\ud800" * 11, "psk": PASSWORD}, CHOOSE),
        ({"ssid": 5, "psk": PASSWORD}, CHOOSE),
        (["Home", PASSWORD], CHOOSE),
        ({"ssid": "Home", "psk": "p" * 7}, BAD_PASSWORD),
        ({"ssid": "Home", "psk": "p" * 64}, BAD_PASSWORD),
        ({"ssid": "Home", "psk": "\U0001f600" * 32}, BAD_PASSWORD),
        ({"ssid": "Home", "psk": None}, BAD_PASSWORD),
        ({"ssid": "Home", "psk": 12345678}, BAD_PASSWORD),
    ],
    ids=[
        "no-ssid",
        "ssid-empty",
        "ssid-only-spaces",
        "ssid-only-javascript-whitespace",
        "ssid-33-bytes",
        "ssid-33-bytes-in-11-characters",
        "ssid-33-bytes-of-lone-surrogates",
        "ssid-a-number",
        "not-an-object",
        "password-7",
        "password-64",
        "password-64-utf16-units-in-32-emoji",
        "password-null",
        "password-a-number",
    ],
)
def test_a_network_that_cannot_be(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    link: RecordingLink,
    body: object,
    error: str,
) -> None:
    porch = online(db, signed_in)

    answer = join(commands_api, porch, body)

    assert (answer.status_code, answer.json()) == (400, {"error": error})
    assert link.published == []


def test_no_body_is_no_network(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = online(db, signed_in)

    answer = commands_api.post(f"/api/devices/{porch.id}/wifi")

    assert (answer.status_code, answer.json()) == (400, {"error": CHOOSE})


def test_the_network_is_checked_before_the_doorbell(
    commands_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    """As in Node: a bad network is a 400 even for a doorbell that is offline."""
    porch = online(db, signed_in, connected=False)

    assert join(commands_api, porch, ssid="", psk=PASSWORD).status_code == 400
    assert join(commands_api, porch, ssid="Home", psk=PASSWORD).status_code == 409


@pytest.mark.parametrize("ask", ["scan", "join"])
@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"connected": False}, WIFI_OFFLINE),
        ({"firmware": firmware(wifi=False)}, UNSUPPORTED),
        ({"firmware": None}, UNSUPPORTED),
    ],
    ids=["offline", "too-old-to-change-networks", "no-hello"],
)
def test_a_doorbell_that_cant_be_asked(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    link: RecordingLink,
    ask: str,
    fields: dict[str, Any],
    error: str,
) -> None:
    porch = online(db, signed_in, **fields)

    answer = (
        scan(commands_api, porch) if ask == "scan" else join(commands_api, porch, ssid="Home", psk=PASSWORD)
    )

    assert (answer.status_code, answer.json()) == (409, {"error": error})
    assert link.published == []


@pytest.mark.parametrize("ask", ["scan", "join"])
def test_a_publish_that_fails_is_502(
    mongodb_uri: str,
    network: FakeNetwork,
    signed_in: SignedInAs,
    db: Database[dict[str, Any]],
    ask: str,
) -> None:
    porch = online(db, signed_in)
    with running(settings(mongodb_uri), network, signed_in, link=FailingLink()) as api:
        answer = scan(api, porch) if ask == "scan" else join(api, porch, ssid="Home", psk=PASSWORD)

    assert (answer.status_code, answer.json()) == (502, {"error": UNREACHABLE})


def test_without_iot_core_every_doorbell_is_offline(
    mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, db: Database[dict[str, Any]]
) -> None:
    """IOT_DATA_ENDPOINT unset: the link says offline, as Node's does."""

    class NoIotCore(RecordingLink):
        async def send(self, device_id: str | None, message: Mapping[str, Any], *, online: bool) -> Delivery:
            return OFFLINE

    porch = online(db, signed_in)
    with running(settings(mongodb_uri), network, signed_in, link=NoIotCore()) as api:
        answer = scan(api, porch)

    assert (answer.status_code, answer.json()) == (409, {"error": WIFI_OFFLINE})


# Who may ask


ASKS = {
    "update-now": ("update", None),
    "scan-for-networks": ("wifi/scan", None),
    "join-a-network": ("wifi", {"ssid": "Home", "psk": PASSWORD}),
}


@pytest.mark.parametrize("name", ASKS)
def test_a_member_may_not(
    commands_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    link: RecordingLink,
    release: dict[str, Any],
    name: str,
) -> None:
    porch = online(db, signed_in, role="member")
    what, body = ASKS[name]

    answer = commands_api.post(f"/api/devices/{porch.id}/{what}", json=body)

    assert (answer.status_code, answer.json()) == (403, {"error": "Only the doorbell owner can do that"})
    assert link.published == []


@pytest.mark.parametrize("name", ASKS)
def test_a_stranger_gets_404(
    commands_api: TestClient, db: Database[dict[str, Any]], release: dict[str, Any], name: str
) -> None:
    porch = a_porch(db, connected=True, presence={"via": "iot", "at": now()}, firmware=firmware())
    what, body = ASKS[name]

    answer = commands_api.post(f"/api/devices/{porch.id}/{what}", json=body)

    assert (answer.status_code, answer.json()) == (404, {"error": "Device not found"})
