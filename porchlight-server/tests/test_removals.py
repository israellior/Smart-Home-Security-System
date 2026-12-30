"""What ends for good (module 7), in-process, with a real database: removing
someone and leaving, deleting a doorbell, the person's own page, signing out
everywhere and deleting the account.

The contract tests pin what Node answers and what the doorbell and the
sockets see. These add what they can't see from outside: the purge's order
(the bucket before the rows that know the objects; the doorbell told only
once its record is gone), that a bucket, IoT Core or KVS failing doesn't
stop it, that Cognito failing stops an account's deletion before anything
here goes, the orders Node is given, and the AWS calls made, call by call.
"""

import asyncio
import json
import logging
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import boto3
import pytest
from botocore.stub import Stubber
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from pymongo.database import Database

from porchlight import accounts, doorbells, events, liveview
from porchlight.accounts import Caller
from porchlight.accounts._cli_credentials import AwsCli
from porchlight.accounts._cognito_admin import AwsCognitoAdmin
from porchlight.accounts._me_routes import EMPTY_NAME, TOO_LONG
from porchlight.doorbells._access import NOT_FOUND, ONLY_OWNER
from porchlight.doorbells._certificates import IotIdentities
from porchlight.doorbells._doorbell_routes import (
    MEMBER_NOT_FOUND,
    ONLY_OWNER_REMOVES,
    OWNER_CANNOT_GO,
    OWNER_CANNOT_LEAVE,
)
from porchlight.doorbells._photos import face_key
from porchlight.doorbells._purge import DELETED
from porchlight.events._bucket import clip_key
from porchlight.liveview._video import KvsVideo
from porchlight.removals._routes import ACCOUNT_DELETED, CANNOT_DELETE, SIGN_IN_AGAIN, USER_NOT_FOUND
from porchlight.shared.doorbell_link import rule_for
from porchlight.shared.redis import EndMember, EndUser, ForgetDoorbell, order_message
from porchlight.shared.settings import Settings
from porchlight.shared.storage import DELETES_AT_ONCE, s3_client
from tests.helpers import (
    FakeNetwork,
    HeardNews,
    HeardOrders,
    MemoryBucket,
    MemoryPhotoBucket,
    Porch,
    RecordingLink,
    SignedInAs,
    a_porch,
    running,
    settings,
)

DOORBELLS = "/api/devices"
ME = "/api/auth/me"
SIGN_OUT_EVERYWHERE = "/api/auth/sign-out-everywhere"

EXAMPLE_ACCOUNT = "123456789012"
"""AWS's own example account, for the ARNs the stubs answer with."""


# Stand-ins for what the purge and the account routes reach


@dataclass
class RecordingIdentities:
    retired: list[str] = field(default_factory=list[str])
    failing: bool = False
    seen: Callable[[str], None] | None = None

    async def retire_all(self, thing_name: str) -> int:
        if self.seen is not None:
            self.seen("retire")
        if self.failing:
            raise RuntimeError("IoT Core can't be reached")
        self.retired.append(thing_name)
        return 1


@dataclass
class RecordingVideo:
    deleted: list[str] = field(default_factory=list[str])
    failing: bool = False
    seen: Callable[[str], None] | None = None

    async def delete(self, device_id: str) -> None:
        if self.seen is not None:
            self.seen("video")
        if self.failing:
            raise RuntimeError("KVS can't be reached")
        self.deleted.append(device_id)


@dataclass
class RecordingCognito:
    deleted: list[str] = field(default_factory=list[str])
    signed_out: list[str] = field(default_factory=list[str])
    failing: bool = False

    async def sign_out(self, usernames: list[str]) -> None:
        self.signed_out += usernames

    async def delete(self, usernames: list[str]) -> None:
        if self.failing:
            raise RuntimeError("Cognito can't be reached")
        self.deleted += usernames


@dataclass
class Parts:
    """Everything the routes reach outside the database, recorded."""

    clips: MemoryBucket = field(default_factory=MemoryBucket)
    photos: MemoryPhotoBucket = field(default_factory=MemoryPhotoBucket)
    link: RecordingLink = field(default_factory=RecordingLink)
    orders: HeardOrders = field(default_factory=HeardOrders)
    identities: RecordingIdentities = field(default_factory=RecordingIdentities)
    video: RecordingVideo = field(default_factory=RecordingVideo)
    cognito: RecordingCognito = field(default_factory=RecordingCognito)


@pytest.fixture
def parts() -> Parts:
    return Parts()


@pytest.fixture
def app(mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, parts: Parts) -> Iterator[TestClient]:
    with running(
        settings(mongodb_uri), network, signed_in, news=HeardNews(), orders=parts.orders, link=parts.link
    ) as client:
        overrides = cast(FastAPI, client.app).dependency_overrides
        overrides[events.clip_bucket] = lambda: parts.clips
        overrides[doorbells.photo_bucket] = lambda: parts.photos
        overrides[doorbells.identities] = lambda: parts.identities
        overrides[liveview.video] = lambda: parts.video
        overrides[accounts.cognito_admin] = lambda: parts.cognito
        yield client


def someone(db: Database[dict[str, Any]], name: str = "Lior", *, usernames: tuple[str, ...] = ()) -> ObjectId:
    """A person with an account, and these identities at Cognito."""
    user_id = ObjectId()
    at = datetime.now(UTC)
    db["users"].insert_one(
        {
            "_id": user_id,
            "name": name,
            "email": f"{user_id}@example.com",
            # Each identity is one person's (users' cognito.sub_1).
            "cognito": [{"sub": f"sub-{u}-{user_id}", "username": u} for u in usernames],
            "createdAt": at,
            "updatedAt": at,
            "__v": 0,
        }
    )
    return user_id


def be(signed_in: SignedInAs, user_id: ObjectId, *, signed_in_ago: timedelta = timedelta(0)) -> None:
    signed_in.caller = Caller(user_id=user_id, auth_time=datetime.now(UTC) - signed_in_ago)


def on(db: Database[dict[str, Any]], porch: Porch, user_id: ObjectId, role: str = "member") -> None:
    at = datetime.now(UTC)
    db["memberships"].insert_one(
        {"device": porch.id, "user": user_id, "role": role, "createdAt": at, "updatedAt": at, "__v": 0}
    )


def with_recordings(db: Database[dict[str, Any]], porch: Porch, parts: Parts) -> None:
    """Two clips, an event, and a person with two photos, in the database
    and in the buckets."""
    for event_id in ("ev-1", "ev-2"):
        db["clips"].insert_one({"device": porch.id, "eventId": event_id, "status": "stored"})
        db["events"].insert_one({"device": porch.id, "eventId": event_id, "kind": "ring"})
        parts.clips.objects[clip_key(porch.device_id, event_id)] = 1000
    db["people"].insert_one(
        {
            "device": porch.id,
            "personId": "p1",
            "name": "Ada",
            "photos": [{"photoId": "f1"}, {"photoId": "f2"}],
        }
    )
    for photo_id in ("f1", "f2"):
        parts.photos.objects[face_key(porch.device_id, "p1", photo_id)] = b"\xff\xd8"


def left_of(db: Database[dict[str, Any]], porch: Porch) -> dict[str, int]:
    """What the database still holds of this doorbell."""
    counts = {
        name: db[name].count_documents({"device": porch.id})
        for name in ("clips", "events", "people", "memberships")
    }
    counts["devices"] = db["devices"].count_documents({"_id": porch.id})
    return counts


NOTHING_LEFT = {"clips": 0, "events": 0, "people": 0, "memberships": 0, "devices": 0}


# Removing someone, and leaving


def test_the_owner_removes_a_member_and_node_closes_their_screens(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = a_porch(db)
    owner, member = someone(db, "Owner"), someone(db, "Member")
    on(db, porch, owner, "owner")
    on(db, porch, member)
    be(signed_in, owner)

    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{member}")

    assert response.status_code == 204
    assert response.content == b""
    assert db["memberships"].count_documents({"device": porch.id, "user": member}) == 0
    assert db["memberships"].count_documents({"device": porch.id, "user": owner}) == 1
    assert parts.orders.messages() == [
        {"order": "end-member", "doorbell": str(porch.id), "user": str(member)}
    ]


def test_a_member_leaves(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = a_porch(db)
    owner, member = someone(db, "Owner"), someone(db, "Member")
    on(db, porch, owner, "owner")
    on(db, porch, member)
    be(signed_in, member)

    assert app.delete(f"{DOORBELLS}/{porch.id}/members/{member}").status_code == 204
    assert db["memberships"].count_documents({"device": porch.id}) == 1
    assert parts.orders.given == [EndMember(doorbell=porch.id, user=member)]


def test_only_the_owner_removes_someone_else(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = a_porch(db)
    owner, member, other = someone(db, "Owner"), someone(db, "Member"), someone(db, "Other")
    on(db, porch, owner, "owner")
    on(db, porch, member)
    on(db, porch, other)
    be(signed_in, member)

    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{other}")
    assert (response.status_code, response.json()) == (403, {"error": ONLY_OWNER_REMOVES})
    # Even for an id that isn't on it: the role is checked before the lookup, as in Node.
    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{ObjectId()}")
    assert (response.status_code, response.json()) == (403, {"error": ONLY_OWNER_REMOVES})
    assert db["memberships"].count_documents({"device": porch.id}) == 3
    assert parts.orders.given == []


def test_the_owner_can_neither_leave_nor_be_removed(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_porch(db)
    owner = someone(db, "Owner")
    on(db, porch, owner, "owner")
    be(signed_in, owner)

    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{owner}")
    assert (response.status_code, response.json()) == (409, {"error": OWNER_CANNOT_LEAVE})
    # Their own id in capitals isn't "me" to Node, which compares it as typed.
    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{str(owner).upper()}")
    assert (response.status_code, response.json()) == (409, {"error": OWNER_CANNOT_GO})
    assert db["memberships"].count_documents({"device": porch.id}) == 1


def test_a_member_in_capitals_is_removed_and_their_screens_closed(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    """Node's own removal misses their sockets here; the order names them as
    the registry keys them."""
    porch = a_porch(db)
    owner, member = someone(db, "Owner"), someone(db, "Member")
    on(db, porch, owner, "owner")
    on(db, porch, member)
    be(signed_in, owner)

    assert app.delete(f"{DOORBELLS}/{porch.id}/members/{str(member).upper()}").status_code == 204
    assert parts.orders.messages()[0]["user"] == str(member)


def test_a_member_using_their_id_in_capitals_is_refused(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_porch(db)
    owner, member = someone(db, "Owner"), someone(db, "Member")
    on(db, porch, owner, "owner")
    on(db, porch, member)
    be(signed_in, member)

    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{str(member).upper()}")
    assert (response.status_code, response.json()) == (403, {"error": ONLY_OWNER_REMOVES})


@pytest.mark.parametrize(
    "user_id", ["nobody", "aaaaaaaaaaaa", "0a0a0a0a0a0a0a0a0a0a0a0", " 0a0a0a0a0a0a0a0a0a0a0a0a"]
)
def test_an_id_that_cant_be_one_is_not_a_member(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, user_id: str
) -> None:
    porch = a_porch(db)
    owner = someone(db, "Owner")
    on(db, porch, owner, "owner")
    be(signed_in, owner)

    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{user_id}")
    assert (response.status_code, response.json()) == (404, {"error": MEMBER_NOT_FOUND})


def test_someone_not_on_it_is_not_a_member(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_porch(db)
    owner, stranger = someone(db, "Owner"), someone(db, "Stranger")
    on(db, porch, owner, "owner")
    be(signed_in, owner)

    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{stranger}")
    assert (response.status_code, response.json()) == (404, {"error": MEMBER_NOT_FOUND})


def test_a_stranger_finds_no_doorbell_to_remove_anyone_from(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_porch(db)
    owner, stranger = someone(db, "Owner"), someone(db, "Stranger")
    on(db, porch, owner, "owner")
    be(signed_in, stranger)

    response = app.delete(f"{DOORBELLS}/{porch.id}/members/{owner}")
    assert (response.status_code, response.json()) == (404, {"error": NOT_FOUND})


# Deleting a doorbell


def test_deleting_a_doorbell_leaves_nothing_of_it(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch, other = a_porch(db), a_porch(db)
    owner, member = someone(db, "Owner"), someone(db, "Member")
    on(db, porch, owner, "owner")
    on(db, porch, member)
    on(db, other, owner, "owner")
    with_recordings(db, porch, parts)
    with_recordings(db, other, parts)
    be(signed_in, owner)

    response = app.delete(f"{DOORBELLS}/{porch.id}")

    assert response.status_code == 204
    assert left_of(db, porch) == NOTHING_LEFT
    assert not [key for key in [*parts.clips.objects, *parts.photos.objects] if f"/{porch.device_id}/" in key]
    # The doorbell is told, as Node tells it, and Node forgets its live calls.
    assert parts.link.to(porch.device_id) == [{"type": "removed", "reason": DELETED}]
    assert parts.orders.given == [ForgetDoorbell(doorbell=porch.id)]
    assert parts.identities.retired == [porch.device_id]
    assert parts.video.deleted == [porch.device_id]
    # The other doorbell is untouched.
    assert left_of(db, other) == {"clips": 2, "events": 2, "people": 1, "memberships": 1, "devices": 1}
    assert len([key for key in parts.clips.objects if f"/{other.device_id}/" in key]) == 2


def test_the_purge_goes_in_nodes_order(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    """The bucket before the rows that know where the objects are; the
    doorbell told only once its record is gone; then Node, IoT Core and KVS."""
    porch = a_porch(db)
    owner = someone(db, "Owner")
    on(db, porch, owner, "owner")
    with_recordings(db, porch, parts)
    be(signed_in, owner)
    timeline: list[tuple[str, dict[str, int]]] = []

    def seen(step: str) -> None:
        timeline.append((step, left_of(db, porch)))

    clips_delete, photos_delete, link_send, give = (
        parts.clips.delete, parts.photos.delete, parts.link.send, parts.orders.give,
    )  # fmt: skip

    async def watched_clips(device_id: str, event_ids: list[str]) -> int:
        seen("clip objects")
        return await clips_delete(device_id, event_ids)

    async def watched_photos(keys: list[str]) -> int:
        seen("photos")
        return await photos_delete(keys)

    async def watched_send(device_id: str | None, message: Any, *, online: bool) -> Any:
        seen("removed")
        return await link_send(device_id, message, online=online)

    async def watched_give(order: Any) -> None:
        seen("order")
        await give(order)

    parts.clips.delete = watched_clips  # type: ignore[method-assign]
    parts.photos.delete = watched_photos  # type: ignore[method-assign]
    parts.link.send = watched_send  # type: ignore[method-assign]
    parts.orders.give = watched_give  # type: ignore[method-assign]
    parts.identities.seen = seen
    parts.video.seen = seen

    assert app.delete(f"{DOORBELLS}/{porch.id}").status_code == 204

    everything = {"clips": 2, "events": 2, "people": 1, "memberships": 1, "devices": 1}
    assert timeline == [
        ("clip objects", everything),
        ("photos", {**everything, "clips": 0}),
        ("removed", NOTHING_LEFT),
        ("order", NOTHING_LEFT),
        ("retire", NOTHING_LEFT),
        ("video", NOTHING_LEFT),
    ]


def test_aws_failing_does_not_stop_a_doorbell_being_deleted(
    app: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    parts: Parts,
    caplog: pytest.LogCaptureFixture,
) -> None:
    porch = a_porch(db)
    owner = someone(db, "Owner")
    on(db, porch, owner, "owner")
    with_recordings(db, porch, parts)
    parts.clips.failing_deletes = parts.photos.failing_deletes = True
    parts.identities.failing = parts.video.failing = True
    be(signed_in, owner)

    with caplog.at_level(logging.ERROR):
        assert app.delete(f"{DOORBELLS}/{porch.id}").status_code == 204

    assert left_of(db, porch) == NOTHING_LEFT
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"Could not remove clips for {porch.device_id}" in logged
    assert f"Could not remove face photos for {porch.device_id}" in logged
    assert f"Could not retire {porch.device_id}'s IoT certificate" in logged
    assert f"Could not delete {porch.device_id}'s KVS channel and stream" in logged


def test_a_doorbell_without_hardware_is_deleted_without_aws(
    app: TestClient, signed_in: SignedInAs, db: Database[dict[str, Any]], parts: Parts
) -> None:
    owner = someone(db, "Owner")
    be(signed_in, owner)
    made = app.post(DOORBELLS, json={"name": "Spare"}).json()["device"]["_id"]

    assert app.delete(f"{DOORBELLS}/{made}").status_code == 204

    assert db["devices"].count_documents({"_id": ObjectId(made)}) == 0
    assert parts.link.published == []
    assert parts.identities.retired == []
    assert parts.video.deleted == []
    assert parts.orders.given == [ForgetDoorbell(doorbell=ObjectId(made))]


def test_only_the_owner_deletes_a_doorbell(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = a_porch(db)
    owner, member, stranger = someone(db, "Owner"), someone(db, "Member"), someone(db, "Stranger")
    on(db, porch, owner, "owner")
    on(db, porch, member)

    be(signed_in, member)
    response = app.delete(f"{DOORBELLS}/{porch.id}")
    assert (response.status_code, response.json()) == (403, {"error": ONLY_OWNER})
    be(signed_in, stranger)
    response = app.delete(f"{DOORBELLS}/{porch.id}")
    assert (response.status_code, response.json()) == (404, {"error": NOT_FOUND})
    response = app.delete(f"{DOORBELLS}/not-an-id")
    assert (response.status_code, response.json()) == (404, {"error": NOT_FOUND})

    assert left_of(db, porch)["devices"] == 1
    assert parts.link.published == []
    assert parts.orders.given == []


# The person's own page


def test_me_is_who_they_are(app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs) -> None:
    person = someone(db, "Lior")
    be(signed_in, person)

    response = app.get(ME)

    assert response.status_code == 200
    assert response.json() == {"user": {"id": str(person), "name": "Lior", "email": f"{person}@example.com"}}


def test_a_field_an_old_account_lacks_is_not_sent(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    person = ObjectId()
    db["users"].insert_one({"_id": person, "email": "old@example.com"})
    be(signed_in, person)

    assert app.get(ME).json() == {"user": {"id": str(person), "email": "old@example.com"}}


def test_someone_without_an_account_here_is_not_found(app: TestClient, signed_in: SignedInAs) -> None:
    be(signed_in, ObjectId())

    for response in (app.get(ME), app.patch(ME, json={"name": "Lior"})):
        assert (response.status_code, response.json()) == (404, {"error": USER_NOT_FOUND})


def test_a_new_name_is_saved_without_the_spaces_around(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    person = someone(db, "Lior")
    before = db["users"].find_one({"_id": person})
    assert before is not None
    be(signed_in, person)

    response = app.patch(ME, json={"name": "\u00a0 Ada Lovelace \n", "email": "ignored@example.com"})

    assert response.status_code == 200
    assert response.json()["user"] == {
        "id": str(person),
        "name": "Ada Lovelace",
        "email": f"{person}@example.com",
    }
    stored = db["users"].find_one({"_id": person})
    assert stored is not None
    assert stored["name"] == "Ada Lovelace"
    assert stored["email"] == f"{person}@example.com"
    assert stored["updatedAt"] > before["updatedAt"]


def test_a_name_is_at_most_a_hundred_characters_as_javascript_counts(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    be(signed_in, someone(db))

    assert app.patch(ME, json={"name": "x" * 100}).status_code == 200
    response = app.patch(ME, json={"name": " " + "x" * 101 + " "})
    assert (response.status_code, response.json()) == (400, {"error": TOO_LONG})
    # 50 faces are 100 units in JavaScript, 51 are 102.
    assert app.patch(ME, json={"name": "\U0001f600" * 50}).status_code == 200
    assert app.patch(ME, json={"name": "\U0001f600" * 51}).status_code == 400


@pytest.mark.parametrize(
    "body", [{"name": ""}, {"name": "   "}, {"name": 7}, {"name": None}, {}, [], None, 5, "Lior"]
)
def test_a_name_that_is_not_a_name_is_400(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, body: object
) -> None:
    """Anything but an object is read as no name at all (Node's `req.body || {}`)."""
    be(signed_in, someone(db))

    response = app.patch(ME, content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert (response.status_code, response.json()) == (400, {"error": EMPTY_NAME})


# Signing out everywhere


def test_signing_out_everywhere(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    person = someone(db, usernames=("google_123", "lior"))
    other = someone(db)
    for user in (person, person, other):
        db["pushsubscriptions"].insert_one({"user": user, "endpoint": f"https://push.example/{ObjectId()}"})
    be(signed_in, person)
    started = datetime.now(UTC) - timedelta(seconds=1)

    response = app.post(SIGN_OUT_EVERYWHERE)

    assert response.status_code == 204
    stored = db["users"].find_one({"_id": person})
    assert stored is not None
    assert stored["signedOutAt"] >= started
    assert stored["updatedAt"] == stored["signedOutAt"]
    assert db["pushsubscriptions"].count_documents({"user": person}) == 0
    assert db["pushsubscriptions"].count_documents({"user": other}) == 1
    assert parts.orders.messages() == [{"order": "end-user", "user": str(person)}]
    assert parts.cognito.signed_out == ["google_123", "lior"]


def test_signing_out_everywhere_without_an_account_here(
    app: TestClient, signed_in: SignedInAs, parts: Parts
) -> None:
    person = ObjectId()
    be(signed_in, person)

    assert app.post(SIGN_OUT_EVERYWHERE).status_code == 204
    assert parts.orders.given == [EndUser(user=person)]
    assert parts.cognito.signed_out == []


# Deleting the account


def test_deleting_an_account_deletes_what_it_owns_and_leaves_the_rest(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    person = someone(db, "Leaving", usernames=("leaving",))
    friend = someone(db, "Friend")
    theirs, friends = a_porch(db), a_porch(db)
    on(db, theirs, person, "owner")
    on(db, theirs, friend)
    on(db, friends, friend, "owner")
    on(db, friends, person)
    with_recordings(db, theirs, parts)
    db["pushsubscriptions"].insert_one({"user": person, "endpoint": "https://push.example/leaving"})
    be(signed_in, person)

    response = app.delete(ME)

    assert response.status_code == 204
    assert parts.cognito.deleted == ["leaving"]
    assert left_of(db, theirs) == NOTHING_LEFT
    assert parts.link.to(theirs.device_id) == [{"type": "removed", "reason": DELETED}]
    assert parts.identities.retired == [theirs.device_id]
    # The friend's doorbell stays, without them.
    assert left_of(db, friends)["devices"] == 1
    assert [m["user"] for m in db["memberships"].find({"device": friends.id})] == [friend]
    assert db["users"].count_documents({"_id": person}) == 0
    assert db["users"].count_documents({"_id": friend}) == 1
    assert db["pushsubscriptions"].count_documents({"user": person}) == 0
    assert parts.orders.messages() == [
        {"order": "forget-doorbell", "doorbell": str(theirs.id)},
        {"order": "end-user", "user": str(person), "reason": ACCOUNT_DELETED},
    ]


def test_an_old_sign_in_has_to_sign_in_again_to_delete_the_account(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    person = someone(db, usernames=("lior",))
    be(signed_in, person, signed_in_ago=timedelta(minutes=10, seconds=5))

    response = app.delete(ME)

    assert (response.status_code, response.json()) == (403, {"error": SIGN_IN_AGAIN, "reauthenticate": True})
    assert db["users"].count_documents({"_id": person}) == 1
    assert parts.cognito.deleted == []


def test_a_sign_in_under_ten_minutes_old_may_delete_the_account(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    person = someone(db)
    be(signed_in, person, signed_in_ago=timedelta(minutes=9, seconds=50))

    assert app.delete(ME).status_code == 204


def test_deleting_an_account_that_is_not_here_is_404(
    app: TestClient, signed_in: SignedInAs, parts: Parts
) -> None:
    be(signed_in, ObjectId())

    response = app.delete(ME)

    assert (response.status_code, response.json()) == (404, {"error": USER_NOT_FOUND})
    assert parts.cognito.deleted == []


def test_cognito_failing_deletes_nothing_here(
    app: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    parts: Parts,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An account gone here but still at Cognito would come back, empty."""
    person = someone(db, usernames=("lior",))
    porch = a_porch(db)
    on(db, porch, person, "owner")
    parts.cognito.failing = True
    be(signed_in, person)

    with caplog.at_level(logging.ERROR):
        response = app.delete(ME)

    assert (response.status_code, response.json()) == (503, {"error": CANNOT_DELETE})
    assert db["users"].count_documents({"_id": person}) == 1
    assert left_of(db, porch)["devices"] == 1
    assert parts.orders.given == []
    assert f"Could not delete {person}'s Cognito identities" in caplog.text


# The orders, as Node read them (porchlight-backend's test/orders.test.js, until 2026-12-30)


def test_the_orders_on_the_channel() -> None:
    doorbell, user = ObjectId("65f0c0ffee0000000000000a"), ObjectId("65f0c0ffee0000000000000b")
    assert order_message(EndMember(doorbell=doorbell, user=user)) == {
        "order": "end-member",
        "doorbell": "65f0c0ffee0000000000000a",
        "user": "65f0c0ffee0000000000000b",
    }
    assert order_message(EndUser(user=user)) == {"order": "end-user", "user": "65f0c0ffee0000000000000b"}
    assert order_message(EndUser(user=user, reason="Account deleted")) == {
        "order": "end-user",
        "user": "65f0c0ffee0000000000000b",
        "reason": "Account deleted",
    }
    assert order_message(ForgetDoorbell(doorbell=doorbell)) == {
        "order": "forget-doorbell",
        "doorbell": "65f0c0ffee0000000000000a",
    }


def test_removed_is_held_for_a_doorbell_that_is_away() -> None:
    rule = rule_for({"type": "removed"})
    assert rule.when_offline is True
    assert rule.expiry is None


# The AWS calls, call by call (botocore's Stubber: nothing leaves the process)

CERT_ID = "0123456789abcdef" * 4
"""A certificate's id: 64 hex digits."""
CERT = f"arn:aws:iot:eu-west-1:{EXAMPLE_ACCOUNT}:cert/{CERT_ID}"


def _iot() -> tuple[Any, Stubber]:
    client = boto3.client("iot", region_name="eu-west-1")  # pyright: ignore[reportUnknownMemberType]
    return client, Stubber(client)


def test_retiring_a_doorbells_identity() -> None:
    client, stub = _iot()
    other = f"arn:aws:iam::{EXAMPLE_ACCOUNT}:role/not-a-certificate"
    stub.add_response(
        "list_thing_principals", {"principals": [CERT], "nextToken": "next"}, {"thingName": "porch-1"}
    )
    stub.add_response(
        "list_thing_principals", {"principals": [other]}, {"thingName": "porch-1", "nextToken": "next"}
    )
    stub.add_response("update_certificate", {}, {"certificateId": CERT_ID, "newStatus": "INACTIVE"})
    stub.add_response("detach_thing_principal", {}, {"thingName": "porch-1", "principal": CERT})
    stub.add_response("list_attached_policies", {"policies": [{"policyName": "doorbell"}]}, {"target": CERT})
    stub.add_response("detach_policy", {}, {"policyName": "doorbell", "target": CERT})
    # AWS sees the detaches a moment late: tried again, as Node does.
    stub.add_client_error(
        "delete_certificate", "DeleteConflictException", expected_params={"certificateId": CERT_ID}
    )
    stub.add_response("delete_certificate", {}, {"certificateId": CERT_ID})
    stub.add_client_error("delete_thing", "InvalidRequestException", expected_params={"thingName": "porch-1"})
    stub.add_response("delete_thing", {}, {"thingName": "porch-1"})

    with stub:
        retired = asyncio.run(IotIdentities(client, pause=0).retire_all("porch-1"))

    assert retired == 1
    stub.assert_no_pending_responses()


def test_a_re_mint_retires_every_certificate_and_keeps_the_thing() -> None:
    client, stub = _iot()
    stub.add_response("list_thing_principals", {"principals": [CERT]}, {"thingName": "porch-1"})
    stub.add_response("update_certificate", {}, {"certificateId": CERT_ID, "newStatus": "INACTIVE"})
    stub.add_response("detach_thing_principal", {}, {"thingName": "porch-1", "principal": CERT})
    stub.add_response("list_attached_policies", {"policies": []}, {"target": CERT})
    stub.add_response("delete_certificate", {}, {"certificateId": CERT_ID})

    # The stub refuses any call not queued: a delete_thing would fail this.
    with stub:
        assert asyncio.run(IotIdentities(client, pause=0).retire_all("porch-1", keep_thing=True)) == 1
    stub.assert_no_pending_responses()


def test_a_doorbell_iot_core_never_knew_has_nothing_to_retire() -> None:
    client, stub = _iot()
    stub.add_client_error(
        "list_thing_principals", "ResourceNotFoundException", expected_params={"thingName": "gone"}
    )
    stub.add_client_error("delete_thing", "ResourceNotFoundException", expected_params={"thingName": "gone"})

    with stub:
        assert asyncio.run(IotIdentities(client, pause=0).retire_all("gone")) == 0
    stub.assert_no_pending_responses()


def test_a_certificate_that_wont_go_is_logged_and_the_thing_still_goes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, stub = _iot()
    stub.add_response("list_thing_principals", {"principals": [CERT]}, {"thingName": "porch-1"})
    stub.add_client_error("update_certificate", "UnauthorizedException")
    stub.add_response("delete_thing", {}, {"thingName": "porch-1"})

    with stub, caplog.at_level(logging.ERROR):
        assert asyncio.run(IotIdentities(client, pause=0).retire_all("porch-1")) == 0
    stub.assert_no_pending_responses()
    assert f"IoT: could not retire {CERT_ID[:10]}... of porch-1: UnauthorizedException" in caplog.text


def _kvs() -> tuple[Any, Stubber]:
    client = boto3.client("kinesisvideo", region_name="eu-west-1")  # pyright: ignore[reportUnknownMemberType]
    return client, Stubber(client)


def test_deleting_a_doorbells_video() -> None:
    client, stub = _kvs()
    channel = f"arn:aws:kinesisvideo:eu-west-1:{EXAMPLE_ACCOUNT}:channel/porchlight-porch-1/1700000000000"
    stream = f"arn:aws:kinesisvideo:eu-west-1:{EXAMPLE_ACCOUNT}:stream/porchlight-porch-1/1700000000001"
    stub.add_response(
        "describe_signaling_channel",
        {"ChannelInfo": {"ChannelARN": channel, "Version": "v1"}},
        {"ChannelName": "porchlight-porch-1"},
    )
    stub.add_response(
        "update_media_storage_configuration",
        {},
        {"ChannelARN": channel, "MediaStorageConfiguration": {"Status": "DISABLED"}},
    )
    stub.add_response("delete_signaling_channel", {}, {"ChannelARN": channel, "CurrentVersion": "v1"})
    stub.add_response(
        "describe_stream",
        {"StreamInfo": {"StreamARN": stream, "Version": "v2"}},
        {"StreamName": "porchlight-porch-1"},
    )
    stub.add_response("delete_stream", {}, {"StreamARN": stream, "CurrentVersion": "v2"})

    with stub:
        asyncio.run(KvsVideo(client).delete("porch-1"))
    stub.assert_no_pending_responses()


def test_a_half_made_pair_of_video_goes_too() -> None:
    client, stub = _kvs()
    stream = f"arn:aws:kinesisvideo:eu-west-1:{EXAMPLE_ACCOUNT}:stream/porchlight-porch-1/1700000000001"
    stub.add_client_error("describe_signaling_channel", "ResourceNotFoundException")
    stub.add_response("describe_stream", {"StreamInfo": {"StreamARN": stream, "Version": "v2"}})
    stub.add_client_error("delete_stream", "ResourceNotFoundException")

    with stub:
        asyncio.run(KvsVideo(client).delete("porch-1"))
    stub.assert_no_pending_responses()


def _cognito() -> tuple[Any, Stubber]:
    client = boto3.client("cognito-idp", region_name="eu-west-1")  # pyright: ignore[reportUnknownMemberType]
    return client, Stubber(client)


POOL = "eu-west-1_Example"


def test_cognito_identities_already_gone_count_as_deleted() -> None:
    client, stub = _cognito()
    stub.add_response("admin_delete_user", {}, {"UserPoolId": POOL, "Username": "google_1"})
    stub.add_client_error("admin_delete_user", "UserNotFoundException")

    with stub:
        asyncio.run(AwsCognitoAdmin(client, POOL).delete(["google_1", "lior"]))
    stub.assert_no_pending_responses()


def test_cognito_refusing_a_deletion_stops_it() -> None:
    client, stub = _cognito()
    stub.add_client_error("admin_delete_user", "TooManyRequestsException")

    with stub, pytest.raises(Exception, match="TooManyRequestsException"):
        asyncio.run(AwsCognitoAdmin(client, POOL).delete(["lior", "never-reached"]))


def test_cognito_refusing_a_sign_out_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    client, stub = _cognito()
    stub.add_client_error("admin_user_global_sign_out", "TooManyRequestsException")
    stub.add_client_error("admin_user_global_sign_out", "UserNotFoundException")
    stub.add_response("admin_user_global_sign_out", {}, {"UserPoolId": POOL, "Username": "c"})

    with stub, caplog.at_level(logging.ERROR):
        asyncio.run(AwsCognitoAdmin(client, POOL).sign_out(["a", "b", "c"]))
    stub.assert_no_pending_responses()
    assert [r.getMessage().split(":")[0] for r in caplog.records] == ["Identity"]
    assert "could not sign a out at Cognito: TooManyRequestsException" in caplog.text


# The bench's credentials for Cognito's admin calls


def test_the_bench_reads_cognitos_credentials_from_the_aws_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    def cli(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        asked.append(command)
        answer = {
            "Version": 1,
            "AccessKeyId": "ASIACLIEXAMPLE",
            "SecretAccessKey": "cli-secret",
            "SessionToken": "cli-token",
            "Expiration": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(answer), stderr="")

    monkeypatch.setattr(subprocess, "run", cli)
    credentials = AwsCli("porchlight").load().get_frozen_credentials()

    assert asked == [
        ["aws", "configure", "export-credentials", "--profile", "porchlight", "--format", "process"]
    ]
    assert (credentials.access_key, credentials.token) == ("ASIACLIEXAMPLE", "cli-token")


def test_the_bench_setting_needs_a_profile(mongodb_uri: str) -> None:
    with pytest.raises(ValidationError, match="AWS_PROFILE"):
        Settings(mongodb_uri=SecretStr(mongodb_uri), cognito_admin_via_cli=True)
    assert Settings(mongodb_uri=SecretStr(mongodb_uri), cognito_admin_via_cli=True, aws_profile="porchlight")


def test_a_bucket_client_has_a_connection_for_each_delete_at_once() -> None:
    """A purge clears a doorbell's clips and photos 16 deletes at a time.
    Past the pool, each extra call would open a connection and drop it."""
    settings = Settings(
        mongodb_uri=SecretStr("mongodb://unused"),
        storage_bucket="porchlight-storage-example",
        aws_region="eu-west-1",
    )
    client = s3_client(settings)
    assert client is not None
    # Config sets its options as attributes at runtime; the stubs don't list them.
    assert vars(client.meta.config)["max_pool_connections"] >= DELETES_AT_ONCE
