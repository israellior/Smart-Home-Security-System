"""The app's main screen (module 6), in-process, with a real database.

The contract tests pin what Node answers. These add what they can't see from
outside: the stored documents field for field (Node reads them all), an
older doorbell's JSON with the fields Mongoose fills in, what is written and
what isn't, the time zones Node takes, the claim's race and its guess limits
shared by every copy, and the share code made again when it collides.
"""

import asyncio
import hashlib
import hmac
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from porchlight.accounts import Caller
from porchlight.doorbells import _doorbell_routes
from porchlight.doorbells._codes import ALPHABET, claim_hash, is_claim_code, share_code
from porchlight.doorbells._doorbell_routes import (
    ALREADY_OWNED,
    CLAIMING_OFF,
    LOOKS_LIKE_A_CLAIM_CODE,
    NO_SHARE_CODE,
    NO_SUCH_CODE,
    NOBODY_YET,
    NOT_A_CLAIM_CODE,
    ONLY_OWNER_CHANGES,
    SHARE_CODE_NEEDED,
    SPENT,
    TOO_MANY,
)
from porchlight.doorbells._doorbells import Doorbells, Memberships
from porchlight.doorbells._rules import NEEDS_NAME, UNKNOWN_TIME_ZONE, is_time_zone
from porchlight.events._events import RANK
from porchlight.shared.database import js_time
from tests.helpers import FakeNetwork, SignedInAs, a_porch, running, settings

KEY = "unit-test-claim-key-0123"
"""The claim codes' key here. Node hashes K3J9XQ under it to NODE_HASH."""

NODE_HASH = "5470935a28db807c66ccab9cf5f5804d46fb87f22a4c5894adf4aa10a5d4a5f5"

DOORBELLS = "/api/devices"

NODE_DEVICE_FIELDS = [
    "_id", "name", "location", "sensitivity", "connected", "presence", "credentialHash",
    "provisionedAt", "iotCertificateId", "iotCertificateIssuedAt", "video", "lastContactAt",
    "claimCodeHash", "claimedAt", "firmware", "setupSsid", "autoUpdate", "timeZone", "update",
    "failedVersion", "motionAlertedAt", "facesRevision", "faces", "createdAt", "updatedAt", "__v",
]  # fmt: skip
"""A doorbell made in the app, as Node's Mongoose stores it (read on the bench, 2026-12-28)."""

NODE_MEMBERSHIP_FIELDS = [
    "_id", "device", "user", "role", "notifMotion", "notifRing", "notifDaily", "lastSeenAt",
    "createdAt", "updatedAt", "__v",
]  # fmt: skip


@pytest.fixture
def app(mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs) -> Iterator[TestClient]:
    """The api with a claim-code key, and a caller who is signed in."""
    with running(settings(mongodb_uri, claim_code_pepper=SecretStr(KEY)), network, signed_in) as client:
        yield client


def someone(db: Database[dict[str, Any]], name: str = "Lior") -> ObjectId:
    """A person with an account."""
    user_id = ObjectId()
    db["users"].insert_one({"_id": user_id, "name": name, "email": f"{user_id}@example.com"})
    return user_id


def be(signed_in: SignedInAs, user_id: ObjectId) -> None:
    signed_in.caller = Caller(user_id=user_id, auth_time=datetime.now(UTC))


def added(app: TestClient, **body: Any) -> dict[str, Any]:
    response = app.post(DOORBELLS, json=body)
    assert response.status_code == 201, response.text
    return response.json()["device"]


def code_of(app: TestClient, doorbell_id: str) -> str:
    response = app.post(f"{DOORBELLS}/{doorbell_id}/share-code")
    assert response.status_code == 200, response.text
    return response.json()["device"]["shareCode"]


def shared(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> tuple[str, ObjectId, ObjectId]:
    """A doorbell with an owner and a member; the member is the caller after."""
    owner, member = someone(db, "Owner"), someone(db, "Member")
    be(signed_in, owner)
    doorbell = added(app)["_id"]
    code = code_of(app, doorbell)
    be(signed_in, member)
    assert app.post(f"{DOORBELLS}/join", json={"shareCode": code}).status_code == 201
    return doorbell, owner, member


# Adding


def test_a_new_doorbell_is_stored_as_node_stores_it(app: TestClient, db: Database[dict[str, Any]]) -> None:
    device = added(app, name="  Porch  ", location=" Side ")

    stored = db["devices"].find_one({"_id": ObjectId(device["_id"])})
    assert stored is not None
    assert list(stored) == NODE_DEVICE_FIELDS
    assert stored["name"] == "Porch"
    assert stored["location"] == "Side"
    assert stored["createdAt"] == stored["updatedAt"]
    assert stored["__v"] == 0
    assert stored["facesRevision"] == 0
    assert stored["autoUpdate"] is True
    membership = db["memberships"].find_one({"device": stored["_id"]})
    assert membership is not None
    assert list(membership) == NODE_MEMBERSHIP_FIELDS
    assert membership["role"] == "owner"
    assert (membership["notifMotion"], membership["notifRing"], membership["notifDaily"]) == (
        True,
        True,
        False,
    )


def test_a_new_doorbell_is_sent_with_the_persons_fields(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    device = added(app)

    assert device["name"] == "Front Door"
    assert device["location"] == ""
    assert device["status"] == "unprovisioned"
    assert device["role"] == "owner"
    assert device["provisioned"] is False
    membership = db["memberships"].find_one({"device": ObjectId(device["_id"])})
    assert membership is not None
    # Never seen: the mark is when they joined.
    assert device["lastSeenAt"] == js_time(membership["createdAt"])
    for secret in ("__v", "credentialHash", "claimCodeHash", "shareCode"):
        assert secret not in device


@pytest.mark.parametrize("body", [{}, {"name": None, "location": None}, {"name": "", "location": ""}])
def test_a_name_left_out_is_front_door(app: TestClient, body: dict[str, Any]) -> None:
    device = added(app, **body)

    assert (device["name"], device["location"]) == ("Front Door", "")


@pytest.mark.parametrize("body", ["null", "[]", '"text"', "5"])
def test_a_body_that_is_not_an_object_is_an_empty_one(app: TestClient, body: str) -> None:
    response = app.post(DOORBELLS, content=body, headers={"Content-Type": "application/json"})

    assert response.status_code == 201
    assert response.json()["device"]["name"] == "Front Door"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"name": 5}, "name must be text"),
        ({"name": False}, "name must be text"),
        ({"location": 5}, "location must be text"),
        ({"name": "   "}, NEEDS_NAME),
        ({"name": "x" * 41}, "name must be at most 40 characters"),
        # JavaScript counts an emoji as two.
        ({"location": "\N{GRINNING FACE}" * 21}, "location must be at most 40 characters"),
    ],
)
def test_a_bad_name_or_location_is_400(app: TestClient, body: dict[str, Any], error: str) -> None:
    response = app.post(DOORBELLS, json=body)

    assert response.status_code == 400
    assert response.json() == {"error": error}


def test_forty_characters_after_trimming_is_fine(app: TestClient) -> None:
    device = added(app, name=" " + "x" * 40 + " ", location="\N{GRINNING FACE}" * 20)

    assert device["name"] == "x" * 40


# The list


def test_the_list_is_in_the_order_joined_with_what_is_new(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    first = added(app, name="First")["_id"]
    second = added(app, name="Second")["_id"]
    someone_elses = a_porch(db)
    mark = datetime.now(UTC)
    db["memberships"].update_one({"device": ObjectId(first)}, {"$set": {"lastSeenAt": mark}})
    events = db["events"]
    for device, rank, at in [
        (first, RANK["ring"], mark + timedelta(seconds=1)),
        (first, RANK["motion"], mark + timedelta(seconds=2)),
        (first, RANK["live"], mark + timedelta(seconds=3)),  # a recording is never "new"
        (first, RANK["ring"], mark - timedelta(seconds=1)),  # seen
        (second, RANK["motion"], mark + timedelta(seconds=1)),
        (someone_elses.id, RANK["ring"], mark + timedelta(seconds=1)),
    ]:
        events.insert_one({"device": ObjectId(device), "kindRank": rank, "receivedAt": at, "at": at})

    devices = app.get(DOORBELLS).json()["devices"]

    assert [(d["name"], d["newEventCount"]) for d in devices] == [("First", 2), ("Second", 1)]


def test_the_list_leaves_out_a_doorbell_that_is_gone(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    kept = added(app, name="Kept")["_id"]
    gone = added(app, name="Gone")["_id"]
    db["devices"].delete_one({"_id": ObjectId(gone)})

    assert [d["_id"] for d in app.get(DOORBELLS).json()["devices"]] == [kept]


def test_an_older_doorbell_is_sent_as_node_sends_it(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    """The same document Node was given on the bench, and what Node sent."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    doorbell = (
        db["devices"]
        .insert_one(
            {
                "name": "Old",
                "deviceId": "old-obs-1",
                "connected": True,
                "firmware": {"version": "r1"},
                "update": {"state": "done", "version": "r1"},
                "faces": {"revision": 3},
                "createdAt": at,
                "updatedAt": at,
            }
        )
        .inserted_id
    )
    db["memberships"].insert_one({"device": doorbell, "user": signed_in.caller.user_id, "role": "member"})

    device = app.get(f"{DOORBELLS}/{doorbell}").json()["device"]

    node_sent: dict[str, Any] = {
        "location": "", "sensitivity": "standard", "presence": None, "provisionedAt": None,
        "iotCertificateId": None, "iotCertificateIssuedAt": None, "video": None,
        "lastContactAt": None, "claimedAt": None, "setupSsid": None, "autoUpdate": True,
        "timeZone": None, "failedVersion": None, "motionAlertedAt": None, "facesRevision": 0,
        "_id": str(doorbell), "name": "Old", "deviceId": "old-obs-1", "connected": True,
        "firmware": {"version": "r1", "updater": False, "wifi": False, "kvsCall": False, "reportedAt": None},
        "update": {"state": "done", "version": "r1", "fromVersion": None, "error": None, "progress": None,
                   "finishedAt": None},
        "faces": {"revision": 3, "model": None, "reportedAt": None},
        "createdAt": "2026-01-01T00:00:00.000Z", "updatedAt": "2026-01-01T00:00:00.000Z",
        "status": "online", "notifMotion": True, "notifRing": True, "notifDaily": False,
        "role": "member", "lastSeenAt": "1970-01-01T00:00:00.000Z", "provisioned": False,
    }  # fmt: skip
    assert device == node_sent
    assert list(device) == list(node_sent)
    assert list(device["firmware"]) == list(node_sent["firmware"])


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({}, "unprovisioned"),
        ({"deviceId": "porch-s1"}, "never-connected"),
        ({"deviceId": "porch-s2", "lastContactAt": datetime(2026, 1, 1, tzinfo=UTC)}, "offline"),
        ({"deviceId": "porch-s3", "connected": True}, "online"),
    ],
)
def test_the_status(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, fields: dict[str, Any], status: str
) -> None:
    doorbell = db["devices"].insert_one({"name": "Door", **fields}).inserted_id
    db["memberships"].insert_one({"device": doorbell, "user": signed_in.caller.user_id, "role": "owner"})

    assert app.get(f"{DOORBELLS}/{doorbell}").json()["device"]["status"] == status


@pytest.mark.parametrize("path", ["nope", "claim", str(ObjectId())])
def test_a_doorbell_that_is_not_yours_is_404(app: TestClient, path: str) -> None:
    for response in (app.get(f"{DOORBELLS}/{path}"), app.patch(f"{DOORBELLS}/{path}", json={"name": "x"})):
        assert response.status_code == 404
        assert response.json() == {"error": "Device not found"}


# Settings


def test_the_owner_changes_the_settings(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell = added(app)["_id"]
    body = {
        "name": " New ",
        "location": "Back",
        "autoUpdate": False,
        "timeZone": "Europe/London",
        "sensitivity": "high",
        "deviceId": "hack",
    }

    device = app.patch(f"{DOORBELLS}/{doorbell}", json=body).json()["device"]

    assert (device["name"], device["location"], device["autoUpdate"], device["timeZone"]) == (
        "New",
        "Back",
        False,
        "Europe/London",
    )
    stored = db["devices"].find_one({"_id": ObjectId(doorbell)})
    assert stored is not None
    assert stored["sensitivity"] == "standard"
    assert "deviceId" not in stored
    assert list(stored) == NODE_DEVICE_FIELDS


def test_nothing_is_written_when_nothing_changes(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell = added(app, name="Porch")["_id"]
    before = db["devices"].find_one({"_id": ObjectId(doorbell)})

    bodies: list[object] = [{"name": " Porch "}, {"autoUpdate": True}, {}, []]
    for body in bodies:
        assert app.patch(f"{DOORBELLS}/{doorbell}", json=body).status_code == 200

    assert db["devices"].find_one({"_id": ObjectId(doorbell)}) == before


def test_a_bad_change_is_400_and_changes_nothing(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell = added(app, name="Porch")["_id"]
    before = db["devices"].find_one({"_id": ObjectId(doorbell)})

    response = app.patch(f"{DOORBELLS}/{doorbell}", json={"name": "Fine", "autoUpdate": "yes"})

    assert response.status_code == 400
    assert response.json() == {"error": "autoUpdate must be true or false"}
    assert db["devices"].find_one({"_id": ObjectId(doorbell)}) == before


def test_a_member_sets_the_time_zone_but_not_the_owners_settings(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    doorbell, _, _ = shared(app, db, signed_in)

    for body in ({"name": "x"}, {"name": 5}, {"autoUpdate": False, "timeZone": "Asia/Tokyo"}):
        response = app.patch(f"{DOORBELLS}/{doorbell}", json=body)
        assert response.status_code == 403
        assert response.json() == {"error": ONLY_OWNER_CHANGES}
    device = app.patch(f"{DOORBELLS}/{doorbell}", json={"timeZone": "Asia/Tokyo"}).json()["device"]
    assert device["timeZone"] == "Asia/Tokyo"
    # A member is never sent the share code.
    assert "shareCode" not in device


MINUS = chr(0x2212)

NODE_TAKES = [
    "Europe/London", "europe/london", "EUROPE/LONDON", "UTC", "utc", "Etc/UTC", "GMT", "+01:00",
    "+0100", "-05", "+00", "+23", "-23:59", "+2359", "+15:00", "+05:30", "-00:00", f"{MINUS}01:00",
    "Asia/Calcutta", "US/Pacific", "EST5EDT", "EST", "Europe/Kyiv", "Europe/Kiev", "Etc/GMT+5",
    "Etc/GMT-14", "Etc/GMT+12", "Asia/Kolkata", "CET", "America/Argentina/ComodRivadavia",
    "UCT", "Zulu", "Universal", "Greenwich", "GB", "Israel", "ROK", "W-SU", "PST8PDT", "MST",
    "HST", "America/Nuuk", "America/Godthab", "Pacific/Kanton", "asia/ho_chi_minh",
    "Asia/Saigon", "Antarctica/Troll", "America/Ciudad_Juarez", "Pacific/Enderbury",
    "Asia/Rangoon", "Europe/Belfast", "America/Montreal", "Africa/Asmera", "Asia/Choibalsan",
]  # fmt: skip
"""Time zones Node 24 took on the bench (2026-12-28), stored as sent."""

NODE_REFUSES = [
    "+1", "+24", "+23:60", "+0960", "+09:5", "+0", "+12:00:00", "+01:00 ", "Mars/Olympus",
    " Europe/London", "Europe/London ", "Z", "UTC+1", "GMT+1", "Factory", "factory",
    "localtime", "posixrules", "right/UTC", "Etc/GMT+13", "Etc/Unknown", "Europe/Kyiv\x00",
    "Europe/", "x" * 65, "", 123, None,
]  # fmt: skip

NODE_ONLY = ["SystemV/AST4", "Canada/East-Saskatchewan", "US/Pacific-New"]
"""Old names Node's ICU still knows and the tz database has dropped: refused
here (the app never sends them; it sends the browser's canonical name)."""


@pytest.mark.parametrize("zone", NODE_TAKES)
def test_a_time_zone_node_takes(zone: str) -> None:
    assert is_time_zone(zone)


@pytest.mark.parametrize("zone", [*NODE_REFUSES, *NODE_ONLY])
def test_a_time_zone_refused(zone: object) -> None:
    assert not is_time_zone(zone)


def test_a_time_zone_is_stored_as_sent(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell = added(app)["_id"]

    assert app.patch(f"{DOORBELLS}/{doorbell}", json={"timeZone": "europe/london"}).status_code == 200
    response = app.patch(f"{DOORBELLS}/{doorbell}", json={"timeZone": "Mars/Olympus"})

    assert response.json() == {"error": UNKNOWN_TIME_ZONE}
    stored = db["devices"].find_one({"_id": ObjectId(doorbell)})
    assert stored is not None
    assert stored["timeZone"] == "europe/london"


# A person's own settings


def test_notification_settings_are_each_persons(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    doorbell, owner, member = shared(app, db, signed_in)

    body = {"notifRing": 0, "notifDaily": "yes", "notifMotion": None, "role": "owner"}
    device = app.patch(f"{DOORBELLS}/{doorbell}/preferences", json=body).json()["device"]

    assert (device["notifMotion"], device["notifRing"], device["notifDaily"]) == (False, False, True)
    assert device["role"] == "member"
    theirs = db["memberships"].find_one({"device": ObjectId(doorbell), "user": owner})
    assert theirs is not None
    assert (theirs["notifMotion"], theirs["notifRing"], theirs["notifDaily"]) == (True, True, False)
    mine = db["memberships"].find_one({"device": ObjectId(doorbell), "user": member})
    assert mine is not None
    assert list(mine) == NODE_MEMBERSHIP_FIELDS


def test_notification_settings_unchanged_write_nothing(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell = added(app)["_id"]
    before = db["memberships"].find_one({"device": ObjectId(doorbell)})

    bodies: list[object] = [{"notifRing": True, "notifDaily": 0}, [], {}]
    for body in bodies:
        assert app.patch(f"{DOORBELLS}/{doorbell}/preferences", json=body).status_code == 200

    assert db["memberships"].find_one({"device": ObjectId(doorbell)}) == before


def test_seeing_moves_the_mark(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell = added(app)["_id"]
    at = datetime.now(UTC)
    db["events"].insert_one(
        {"device": ObjectId(doorbell), "kindRank": RANK["ring"], "receivedAt": at, "at": at}
    )
    assert app.get(DOORBELLS).json()["devices"][0]["newEventCount"] == 1

    seen = app.post(f"{DOORBELLS}/{doorbell}/seen").json()

    stored = db["memberships"].find_one({"device": ObjectId(doorbell)})
    assert stored is not None
    assert seen == {"lastSeenAt": js_time(stored["lastSeenAt"])}
    listed = app.get(DOORBELLS).json()["devices"][0]
    assert (listed["newEventCount"], listed["lastSeenAt"]) == (0, seen["lastSeenAt"])


# Share codes and joining


def test_a_share_code_is_made_on_demand_and_a_new_one_replaces_it(
    app: TestClient, db: Database[dict[str, Any]]
) -> None:
    doorbell = added(app)["_id"]

    first, second = code_of(app, doorbell), code_of(app, doorbell)

    for code in (first, second):
        assert code.startswith("PORCH-")
        assert len(code) == 12
        assert all(character in ALPHABET for character in code[6:])
    stored = db["devices"].find_one({"_id": ObjectId(doorbell)})
    assert stored is not None
    assert stored["shareCode"] == second


def test_a_share_code_taken_already_is_made_again(
    app: TestClient, db: Database[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    db["devices"].insert_one({"name": "Other", "shareCode": "PORCH-TAKEN2"})
    doorbell = added(app)["_id"]
    codes = iter(["PORCH-TAKEN2", "PORCH-TAKEN2", "PORCH-FREE23"])
    monkeypatch.setattr(_doorbell_routes, "new_share_code", lambda: next(codes))

    assert code_of(app, doorbell) == "PORCH-FREE23"


def test_five_share_codes_taken_is_503(
    app: TestClient, db: Database[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    db["devices"].insert_one({"name": "Other", "shareCode": "PORCH-TAKEN3"})
    doorbell = added(app)["_id"]
    monkeypatch.setattr(_doorbell_routes, "new_share_code", lambda: "PORCH-TAKEN3")

    response = app.post(f"{DOORBELLS}/{doorbell}/share-code")

    assert response.status_code == 503
    assert response.json() == {"error": NO_SHARE_CODE}


def test_joining_with_a_loosely_typed_code(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    owner, member = someone(db), someone(db)
    be(signed_in, owner)
    doorbell = added(app)["_id"]
    code = code_of(app, doorbell)
    be(signed_in, member)

    joined = app.post(f"{DOORBELLS}/join", json={"shareCode": " porch " + code[6:].lower()})
    again = app.post(f"{DOORBELLS}/join", json={"shareCode": code})

    assert joined.status_code == 201
    assert joined.json()["device"]["role"] == "member"
    assert "shareCode" not in joined.json()["device"]
    assert again.status_code == 200
    assert again.json()["alreadyMember"] is True
    stored = db["memberships"].find_one({"device": ObjectId(doorbell), "user": member})
    assert stored is not None
    assert list(stored) == NODE_MEMBERSHIP_FIELDS
    assert stored["role"] == "member"


def test_two_joins_at_once_by_one_person(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other request got in between the check and the write."""
    owner, member = someone(db), someone(db)
    be(signed_in, owner)
    doorbell = added(app)["_id"]
    code = code_of(app, doorbell)
    be(signed_in, member)
    real_get = Memberships.get
    calls = 0

    async def missed_first(self: Memberships, doorbell_id: ObjectId, user_id: ObjectId) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            db["memberships"].insert_one({"device": doorbell_id, "user": user_id, "role": "member"})
            return None
        return await real_get(self, doorbell_id, user_id)

    monkeypatch.setattr(Memberships, "get", missed_first)

    response = app.post(f"{DOORBELLS}/join", json={"shareCode": code})

    assert response.status_code == 200
    assert response.json()["alreadyMember"] is True


@pytest.mark.parametrize(
    ("body", "status", "error"),
    [
        ({}, 400, SHARE_CODE_NEEDED),
        ({"shareCode": ""}, 400, SHARE_CODE_NEEDED),
        ({"shareCode": "PORCH"}, 400, SHARE_CODE_NEEDED),
        ({"shareCode": "PORCH-NOPE99"}, 404, NO_SUCH_CODE),
        ({"shareCode": 123}, 404, NO_SUCH_CODE),
        ({"shareCode": {"a": 1}}, 404, NO_SUCH_CODE),
        ({"shareCode": True}, 404, NO_SUCH_CODE),
        ({"shareCode": "abc-def"}, 404, LOOKS_LIKE_A_CLAIM_CODE),
    ],
)
def test_a_code_that_finds_nothing(app: TestClient, body: dict[str, Any], status: int, error: str) -> None:
    response = app.post(f"{DOORBELLS}/join", json=body)

    assert response.status_code == status
    assert response.json() == {"error": error}


def test_a_doorbell_nobody_owns_cannot_be_joined(app: TestClient, db: Database[dict[str, Any]]) -> None:
    db["devices"].insert_one({"name": "Orphan", "shareCode": "PORCH-ZZZZZ9"})

    response = app.post(f"{DOORBELLS}/join", json={"shareCode": "PORCH-ZZZZZ9"})

    assert response.status_code == 409
    assert response.json() == {"error": NOBODY_YET}


def test_revoking_stops_new_joins_and_keeps_members(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    doorbell, owner, _ = shared(app, db, signed_in)
    be(signed_in, owner)
    code = code_of(app, doorbell)

    device = app.delete(f"{DOORBELLS}/{doorbell}/share-code").json()["device"]

    assert "shareCode" not in device
    stored = db["devices"].find_one({"_id": ObjectId(doorbell)})
    assert stored is not None
    assert "shareCode" not in stored
    be(signed_in, someone(db))
    assert app.post(f"{DOORBELLS}/join", json={"shareCode": code}).status_code == 404
    assert db["memberships"].count_documents({"device": ObjectId(doorbell)}) == 2


def test_only_the_owner_hands_out_codes(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    doorbell, _, _ = shared(app, db, signed_in)

    for response in (
        app.post(f"{DOORBELLS}/{doorbell}/share-code"),
        app.delete(f"{DOORBELLS}/{doorbell}/share-code"),
    ):
        assert response.status_code == 403
        assert response.json() == {"error": "Only the doorbell owner can do that"}


def test_the_members_list(app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs) -> None:
    doorbell, owner, member = shared(app, db, signed_in)
    gone = ObjectId()
    db["memberships"].insert_one({"device": ObjectId(doorbell), "user": gone, "role": "member"})

    listed = app.get(f"{DOORBELLS}/{doorbell}/members").json()["members"]

    joined = {
        m["user"]: m["createdAt"]
        for m in db["memberships"].find({"device": ObjectId(doorbell), "user": {"$ne": gone}})
    }
    assert listed == [
        {
            "userId": str(owner),
            "name": "Owner",
            "email": f"{owner}@example.com",
            "role": "owner",
            "joinedAt": js_time(joined[owner]),
            "isYou": False,
        },
        {
            "userId": str(member),
            "name": "Member",
            "email": f"{member}@example.com",
            "role": "member",
            "joinedAt": js_time(joined[member]),
            "isYou": True,
        },
    ]


# Claiming


def hardware(db: Database[dict[str, Any]]) -> tuple[ObjectId, str]:
    """New hardware with a claim code of its own, nobody on it: its id and the code."""
    code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    return a_porch(db, claimCodeHash=claim_hash(KEY, code), claimedAt=None).id, code


def test_a_claim_code_is_hashed_as_node_hashes_it() -> None:
    assert claim_hash(KEY, "k3j-9xq") == NODE_HASH
    key = "cl\N{LATIN SMALL LETTER E WITH ACUTE}-de-test-\N{LATIN SMALL LETTER U WITH DIAERESIS}n"
    key += "\N{LATIN SMALL LETTER I WITH DIAERESIS}code-\N{SNOWMAN}"
    assert claim_hash(key, "ABC234") == "04721674c993897717ab3b264ac30022b8b94e24929eb11aa84ccbbc5e688cfe"
    assert claim_hash(KEY, "K3J9XQ") == hmac.new(KEY.encode(), b"K3J9XQ", hashlib.sha256).hexdigest()


@pytest.mark.parametrize(
    ("typed", "shaped"),
    [
        ("k3j9xq", True),
        ("K3J-9XQ", True),
        ("K3J9X0", False),
        ("K3J9X", False),
        (123456, False),
        (None, False),
    ],
)
def test_a_claim_codes_shape(typed: object, shaped: bool) -> None:
    assert is_claim_code(typed) is shaped


def test_a_share_code_as_typed() -> None:
    assert share_code(" porch-abc 123 ") == "PORCH-ABC123"
    assert share_code("abc123") == "PORCH-ABC123"
    assert share_code(["porch", "x"]) == "PORCH-X"
    assert share_code(None) == ""


def test_claiming_makes_you_the_owner(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell, code = hardware(db)

    response = app.post(f"{DOORBELLS}/claim", json={"claimCode": f" {code[:3].lower()} {code[3:]}"})

    assert response.status_code == 201
    device = response.json()["device"]
    assert (device["_id"], device["role"], device["provisioned"]) == (str(doorbell), "owner", True)
    stored = db["devices"].find_one({"_id": doorbell})
    assert stored is not None
    assert device["claimedAt"] == js_time(stored["claimedAt"])
    membership = db["memberships"].find_one({"device": doorbell})
    assert membership is not None
    assert list(membership) == NODE_MEMBERSHIP_FIELDS
    assert membership["role"] == "owner"


def test_a_spent_code_is_409_for_everyone(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    _, code = hardware(db)
    assert app.post(f"{DOORBELLS}/claim", json={"claimCode": code}).status_code == 201

    for who in (signed_in.caller.user_id, someone(db)):
        be(signed_in, who)
        response = app.post(f"{DOORBELLS}/claim", json={"claimCode": code})
        assert response.status_code == 409
        assert response.json() == {"error": SPENT}


def test_someone_on_it_already_is_told_so(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    """Hardware whose claim was lost (claimedAt unset) with them on it."""
    doorbell, code = hardware(db)
    db["memberships"].insert_one({"device": doorbell, "user": signed_in.caller.user_id, "role": "member"})

    response = app.post(f"{DOORBELLS}/claim", json={"claimCode": code})

    assert response.status_code == 200
    assert response.json()["alreadyMember"] is True


def test_hardware_with_an_owner_is_409(app: TestClient, db: Database[dict[str, Any]]) -> None:
    doorbell, code = hardware(db)
    db["memberships"].insert_one({"device": doorbell, "user": ObjectId(), "role": "owner"})

    response = app.post(f"{DOORBELLS}/claim", json={"claimCode": code})

    assert response.status_code == 409
    assert response.json() == {"error": ALREADY_OWNED}


@pytest.mark.parametrize(
    ("body", "status", "error"),
    [
        ({"claimCode": "abc"}, 400, NOT_A_CLAIM_CODE),
        ({"claimCode": 123456}, 400, NOT_A_CLAIM_CODE),
        ({"claimCode": None}, 400, NOT_A_CLAIM_CODE),
        ([], 400, NOT_A_CLAIM_CODE),
        ({"claimCode": "ZZZZZ2"}, 404, NO_SUCH_CODE),
    ],
)
def test_a_claim_that_finds_nothing(app: TestClient, body: object, status: int, error: str) -> None:
    response = app.post(f"{DOORBELLS}/claim", json=body)

    assert response.status_code == status
    assert response.json() == {"error": error}


@pytest.mark.parametrize("key", [None, "fifteen-chars!!"])
def test_without_a_key_claiming_is_off(
    mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, key: str | None
) -> None:
    app_settings = settings(mongodb_uri, claim_code_pepper=SecretStr(key) if key else None)
    with running(app_settings, network, signed_in) as app:
        response = app.post(f"{DOORBELLS}/claim", json={"claimCode": "K3J9XQ"})

    assert response.status_code == 503
    assert response.json() == {"error": CLAIMING_OFF}


def test_ten_wrong_codes_and_the_eleventh_is_429_on_any_copy(
    mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs
) -> None:
    app_settings = settings(mongodb_uri, claim_code_pepper=SecretStr(KEY))
    with running(app_settings, network, signed_in) as one, running(app_settings, network, signed_in) as two:
        for n in range(10):
            copy = one if n % 2 else two
            assert (
                copy.post(f"{DOORBELLS}/claim", json={"claimCode": f"ZZZZZ{ALPHABET[n]}"}).status_code == 404
            )

        response = one.post(f"{DOORBELLS}/claim", json={"claimCode": "ZZZZZY"})

    assert response.status_code == 429
    assert response.json() == {"error": TOO_MANY}
    assert 590 <= int(response.headers["Retry-After"]) <= 600


def test_five_tries_at_one_code_from_anyone_and_the_sixth_is_429(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    for _ in range(5):
        be(signed_in, someone(db))
        assert app.post(f"{DOORBELLS}/claim", json={"claimCode": "YYYYY2"}).status_code == 404

    be(signed_in, someone(db))
    response = app.post(f"{DOORBELLS}/claim", json={"claimCode": "YYYYY2"})

    assert response.status_code == 429
    assert 3590 <= int(response.headers["Retry-After"]) <= 3600


def test_a_claim_that_works_forgives_the_misses(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    _, code = hardware(db)
    for n in range(9):
        app.post(f"{DOORBELLS}/claim", json={"claimCode": f"XXXXX{ALPHABET[n]}"})
    assert app.post(f"{DOORBELLS}/claim", json={"claimCode": code}).status_code == 201

    statuses = [
        app.post(f"{DOORBELLS}/claim", json={"claimCode": f"WWWWW{ALPHABET[n]}"}).status_code
        for n in range(10)
    ]

    assert statuses == [404] * 10


def test_a_claim_whose_owner_cannot_be_written_is_undone(
    app: TestClient, db: Database[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    doorbell, code = hardware(db)

    async def broken(*_: object) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(Memberships, "add", broken)

    response = app.post(f"{DOORBELLS}/claim", json={"claimCode": code})

    assert response.status_code == 500
    stored = db["devices"].find_one({"_id": doorbell})
    assert stored is not None
    assert stored["claimedAt"] is None


def test_of_five_claims_at_once_one_wins(mongodb_uri: str, db: Database[dict[str, Any]]) -> None:
    doorbell, _ = hardware(db)

    async def race() -> list[object]:
        client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongodb_uri, tz_aware=True)
        try:
            doorbells = Doorbells(client.get_default_database())
            return list(await asyncio.gather(*(doorbells.claim(doorbell) for _ in range(5))))
        finally:
            await client.close()

    assert sum(result is not None for result in asyncio.run(race())) == 1


def test_a_doorbell_has_one_owner_at_most(app: TestClient, db: Database[dict[str, Any]]) -> None:
    """The database enforces it, with Node's index, made at start."""
    doorbell, _ = hardware(db)
    db["memberships"].insert_one({"device": doorbell, "user": ObjectId(), "role": "owner"})

    with pytest.raises(DuplicateKeyError):
        db["memberships"].insert_one({"device": doorbell, "user": ObjectId(), "role": "owner"})


def test_nodes_indexes_are_made_at_start(app: TestClient, db: Database[dict[str, Any]]) -> None:
    devices = {index["name"]: index for index in db["devices"].list_indexes()}
    memberships = {index["name"]: index for index in db["memberships"].list_indexes()}

    for field in ("deviceId", "shareCode", "claimCodeHash"):
        assert devices[f"{field}_1"]["unique"] is True
        assert devices[f"{field}_1"]["partialFilterExpression"] == {field: {"$type": "string"}}
    assert {"device_1", "user_1", "device_1_user_1", "device_1_role_1"} <= set(memberships)
    assert memberships["device_1_role_1"]["partialFilterExpression"] == {"role": "owner"}
