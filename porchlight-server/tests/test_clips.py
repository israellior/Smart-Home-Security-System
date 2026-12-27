"""The doorbell's clip upload, playback links and the hourly clean-up,
in-process, with a real database and the bucket in memory.

The contract tests drive the same steps through S3Mock. These add the stored
clip records (Node's recordings code writes the same collection until it
moves), the order of the live news, the doorbell's credential, and the
clean-up, which nothing outside can wait an hour for.
"""

import functools
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo.database import Database
from redis.asyncio.cluster import RedisCluster

from porchlight.doorbells._access import INVALID_CREDENTIAL, MISSING
from porchlight.events._bucket import clip_key, pending_key
from porchlight.events._retention import BATCH, sweep, sweep_if_ours
from porchlight.events._routes import (
    BAD_SIZE,
    MAX_CLIP_BYTES,
    NO_CLIP,
    NO_STORAGE,
    NOT_UPLOADED,
    TOO_BIG,
)
from porchlight.events._routes import bucket as clip_bucket
from porchlight.shared.database import js_time
from porchlight.shared.redis import Leases
from tests.helpers import (
    HeardNews,
    MemoryBucket,
    Porch,
    SignedInAs,
    a_person,
    a_porch,
    days_ago,
    resources_of,
)

CLIP_FIELDS = {
    "_id", "device", "eventId", "status", "bytes", "durationMs", "partial", "recordedBy", "confirmedAt",
    "createdAt", "updatedAt", "__v",
}  # fmt: skip
"""A clip's fields as Node's Mongoose writes them (observed on the bench)."""


def clip_of(db: Database[dict[str, Any]], porch: Porch, event_id: str) -> dict[str, Any]:
    found = db["clips"].find_one({"device": porch.id, "eventId": event_id})
    assert found is not None, f"no clip for {event_id}"
    return found


def event_of(db: Database[dict[str, Any]], porch: Porch, event_id: str) -> dict[str, Any] | None:
    return db["events"].find_one({"device": porch.id, "eventId": event_id})


def minutes_ago(minutes: float) -> str:
    return js_time(datetime.now(UTC) - timedelta(minutes=minutes))


def grant(api: TestClient, porch: Porch, event_id: str, **body: Any) -> Any:
    return api.post(f"/api/clips/{event_id}/upload-url", headers=porch.credential, json=body)


def confirm(api: TestClient, porch: Porch, event_id: str, **body: Any) -> Any:
    return api.post(f"/api/clips/{event_id}/confirm", headers=porch.credential, json=body)


# The upload, in three steps


def test_the_doorbells_clip_in_three_steps(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket, news: HeardNews
) -> None:
    porch = a_porch(db)
    a_person(db, porch)

    granted = grant(events_api, porch, "e1", bytes=1024)

    assert granted.status_code == 201
    pending = clip_of(db, porch, "e1")
    assert granted.json() == {
        "url": f"https://bucket.example/{pending_key(porch.device_id, 'e1')}",
        "method": "PUT",
        "headers": {"Content-Type": "video/mp4"},
        "expiresAt": js_time(pending["createdAt"] + timedelta(minutes=15)),
        "status": "pending",
    }
    assert set(pending) == CLIP_FIELDS
    assert (pending["status"], pending["bytes"], pending["partial"], pending["__v"]) == (
        "pending",
        None,
        False,
        0,
    )

    bucket.upload(porch.device_id, "e1", 1024)
    happened = minutes_ago(1)
    confirmed = confirm(
        events_api, porch, "e1", kind="motion", at=happened, bytes=1024, durationMs=15000.0, partial=0
    )

    assert confirmed.status_code == 204
    assert confirmed.content == b""
    clip = clip_of(db, porch, "e1")
    assert (clip["_id"], clip["createdAt"]) == (pending["_id"], pending["createdAt"])
    assert (clip["status"], clip["bytes"], clip["partial"]) == ("stored", 1024, False)
    # Whole, as Node's driver stores 15000.0.
    assert clip["durationMs"] == 15000
    assert isinstance(clip["durationMs"], int)
    assert isinstance(clip["confirmedAt"], datetime)
    assert bucket.objects == {clip_key(porch.device_id, "e1"): 1024}
    event = event_of(db, porch, "e1")
    assert event is not None
    assert (event["kindRank"], js_time(event["at"])) == (0, happened)
    # The event first: a browser waiting on the alert hears of its clip after it.
    assert [frame["type"] for frame in news.frames()] == ["event", "clip"]
    assert news.frames("clip") == [
        {"type": "clip", "eventId": "e1", "clip": {"durationMs": 15000, "partial": False, "bytes": 1024}}
    ]


def test_confirming_again_finds_it_moved_and_keeps_what_the_first_confirm_said(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    grant(events_api, porch, "e1")
    bucket.upload(porch.device_id, "e1", 2048)
    confirm(events_api, porch, "e1", kind="motion", at=minutes_ago(2), durationMs=9000, partial=True)

    # The motion turned out to be a ring: a confirm with no new upload behind it.
    again = confirm(events_api, porch, "e1", kind="ring", at=minutes_ago(1))

    assert again.status_code == 204
    clip = clip_of(db, porch, "e1")
    assert (clip["durationMs"], clip["partial"], clip["bytes"]) == (9000, True, 2048)
    event = event_of(db, porch, "e1")
    assert event is not None
    assert event["kindRank"] == 1
    assert bucket.objects == {clip_key(porch.device_id, "e1"): 2048}


def test_a_clip_can_come_before_its_alert_and_files_it(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    bucket.upload(porch.device_id, "e1", 10)

    confirmed = confirm(events_api, porch, "e1", kind="ring", at=minutes_ago(1))

    assert confirmed.status_code == 204
    assert event_of(db, porch, "e1") is not None
    assert set(clip_of(db, porch, "e1")) == CLIP_FIELDS


def test_a_confirm_with_nothing_uploaded_is_409_and_files_nothing(
    events_api: TestClient, db: Database[dict[str, Any]], news: HeardNews
) -> None:
    porch = a_porch(db)
    grant(events_api, porch, "e1")

    answer = confirm(events_api, porch, "e1", kind="ring", at=minutes_ago(1))

    assert answer.status_code == 409
    assert answer.json() == {"error": NOT_UPLOADED}
    assert event_of(db, porch, "e1") is None
    assert news.told == []


def test_a_confirm_whose_size_disagrees_is_409_and_the_upload_stays_pending(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    bucket.upload(porch.device_id, "e1", 1024)

    answer = confirm(events_api, porch, "e1", kind="ring", at=minutes_ago(1), bytes=1000)

    assert answer.status_code == 409
    assert answer.json() == {"error": "Uploaded 1024 bytes but confirm says 1000 - re-upload"}
    assert bucket.objects == {pending_key(porch.device_id, "e1"): 1024}
    assert event_of(db, porch, "e1") is None


def test_a_confirm_that_says_no_kind_is_400_and_the_upload_stays_pending(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    bucket.upload(porch.device_id, "e1", 1024)

    answer = confirm(events_api, porch, "e1", at=minutes_ago(1))

    assert answer.status_code == 400
    assert answer.json() == {"error": 'Unknown kind "undefined"'}
    assert bucket.objects == {pending_key(porch.device_id, "e1"): 1024}


@pytest.mark.parametrize("size", [0, -1, 1.5, "10", True, None])
def test_a_size_that_isnt_a_positive_whole_number_is_400(
    events_api: TestClient, db: Database[dict[str, Any]], size: object
) -> None:
    porch = a_porch(db)

    answer = grant(events_api, porch, "e1", bytes=size)

    assert answer.status_code == 400
    assert answer.json() == {"error": BAD_SIZE}
    assert db["clips"].count_documents({"device": porch.id}) == 0


@pytest.mark.parametrize(
    ("size", "status"), [(MAX_CLIP_BYTES, 201), (MAX_CLIP_BYTES + 1, 400), (1000.0, 201)]
)
def test_a_clip_can_be_up_to_100_mib(
    events_api: TestClient, db: Database[dict[str, Any]], size: float, status: int
) -> None:
    answer = grant(events_api, a_porch(db), "e1", bytes=size)

    assert answer.status_code == status
    if status == 400:
        assert answer.json() == {"error": TOO_BIG}


def test_asking_again_for_a_grant_finds_the_same_clip(
    events_api: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db)

    grant(events_api, porch, "e1")
    grant(events_api, porch, "e1", bytes=5)

    assert db["clips"].count_documents({"device": porch.id, "eventId": "e1"}) == 1


# The doorbell's credential


@pytest.mark.parametrize(
    ("authorization", "error"),
    [
        (None, MISSING),
        ("Basic abc", MISSING),
        ("Bearer", MISSING),
        ("Bearer ", MISSING),
        ("Bearer pl_{device}", INVALID_CREDENTIAL),
        ("Bearer pl_{device}_wrong", INVALID_CREDENTIAL),
        ("Bearer xx_{device}_{secret}", INVALID_CREDENTIAL),
        ("Bearer pl_{upper}_{secret}", INVALID_CREDENTIAL),
        ("Bearer pl_porch-nobody_{secret}", INVALID_CREDENTIAL),
        ("bearer pl_{device}_{secret}", MISSING),
    ],
)
def test_without_its_credential_the_doorbell_gets_401_and_nothing_is_kept(
    events_api: TestClient, db: Database[dict[str, Any]], authorization: str | None, error: str
) -> None:
    porch = a_porch(db)
    headers: dict[str, str] = {}
    if authorization is not None:
        headers["Authorization"] = authorization.format(
            device=porch.device_id, upper=porch.device_id.upper(), secret=porch.secret
        )

    answer = events_api.post("/api/clips/e1/upload-url", headers=headers, json={})

    assert answer.status_code == 401
    assert answer.json() == {"error": error}
    assert db["clips"].count_documents({"device": porch.id}) == 0


def test_words_after_the_credential_are_ignored_as_node_ignores_them(
    events_api: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db)

    answer = events_api.post(
        "/api/clips/e1/upload-url", headers={"Authorization": f"{porch.credential['Authorization']} extra"}
    )

    assert answer.status_code == 201


def test_the_doorbells_last_contact_is_noted_at_most_once_a_minute(
    events_api: TestClient, db: Database[dict[str, Any]]
) -> None:
    porch = a_porch(db)

    grant(events_api, porch, "e1")
    first = db["devices"].find_one({"_id": porch.id})
    grant(events_api, porch, "e2")
    second = db["devices"].find_one({"_id": porch.id})
    db["devices"].update_one(
        {"_id": porch.id}, {"$set": {"lastContactAt": datetime.now(UTC) - timedelta(minutes=2)}}
    )
    grant(events_api, porch, "e3")
    third = db["devices"].find_one({"_id": porch.id})

    assert first is not None
    assert second is not None
    assert third is not None
    assert isinstance(first["lastContactAt"], datetime)
    assert first["updatedAt"] == first["lastContactAt"]
    assert second["lastContactAt"] == first["lastContactAt"]
    assert third["lastContactAt"] > first["lastContactAt"]


# Playback


def test_a_stored_clip_has_a_link_for_15_minutes_and_a_pending_one_has_none(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    db["clips"].insert_many(
        [
            {
                "device": porch.id,
                "eventId": "e1",
                "status": "stored",
                "bytes": 9,
                "durationMs": 8,
                "partial": False,
            },
            {"device": porch.id, "eventId": "e2", "status": "pending", "bytes": None},
        ]
    )
    before = datetime.now(UTC)

    link = events_api.get(f"{porch.events}/e1/clip")
    nothing = events_api.get(f"{porch.events}/e2/clip")

    assert link.status_code == 200
    body = link.json()
    assert body["url"] == f"https://bucket.example/{clip_key(porch.device_id, 'e1')}"
    assert (body["durationMs"], body["partial"], body["bytes"]) == (8, False, 9)
    assert body["expiresAt"] >= js_time(before + timedelta(minutes=15))
    assert nothing.status_code == 404
    assert nothing.json() == {"error": NO_CLIP}


def test_without_a_bucket_the_clip_routes_are_503(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    cast(FastAPI, events_api.app).dependency_overrides[clip_bucket] = lambda: None
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)

    answers = [
        grant(events_api, porch, "e1"),
        confirm(events_api, porch, "e1", kind="ring"),
        events_api.get(f"{porch.events}/e1/clip"),
    ]

    assert [(answer.status_code, answer.json()) for answer in answers] == [(503, {"error": NO_STORAGE})] * 3


# The hourly clean-up


def an_old_event(
    db: Database[dict[str, Any]],
    bucket: MemoryBucket,
    porch: Porch,
    event_id: str,
    *,
    days: float,
    saved: bool = False,
) -> None:
    """An event that arrived `days` ago, with its clip."""
    arrived = days_ago(days)
    db["events"].insert_one(
        {
            "device": porch.id,
            "eventId": event_id,
            "kindRank": 0,
            "at": arrived,
            "receivedAt": arrived,
            "meta": {},
            "savedAt": arrived if saved else None,
            "savedBy": {"id": "someone", "name": "Lior"} if saved else None,
        }
    )
    db["clips"].insert_one({"device": porch.id, "eventId": event_id, "status": "stored", "bytes": 5})
    bucket.objects[clip_key(porch.device_id, event_id)] = 5


def sweep_now(api: TestClient, bucket: MemoryBucket | None) -> int:
    portal = api.portal
    assert portal is not None
    return portal.call(functools.partial(sweep, resources_of(api), bucket, at=datetime.now(UTC)))


def event_ids(db: Database[dict[str, Any]], collection: str, porch: Porch) -> set[str]:
    return {document["eventId"] for document in db[collection].find({"device": porch.id})}


def test_the_sweep_takes_what_nobody_saved_with_its_clip_and_keeps_the_rest(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    an_old_event(db, bucket, porch, "due", days=8)
    an_old_event(db, bucket, porch, "saved", days=8, saved=True)
    an_old_event(db, bucket, porch, "recent", days=6)

    removed = sweep_now(events_api, bucket)

    assert removed >= 1
    assert event_ids(db, "events", porch) == {"saved", "recent"}
    assert event_ids(db, "clips", porch) == {"saved", "recent"}
    assert set(bucket.objects) == {clip_key(porch.device_id, "saved"), clip_key(porch.device_id, "recent")}


def test_a_backlog_longer_than_a_batch_goes_in_one_sweep(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    arrived = days_ago(9)
    db["events"].insert_many(
        [
            {
                "device": porch.id,
                "eventId": f"e{n}",
                "kindRank": 0,
                "at": arrived,
                "receivedAt": arrived,
                "savedAt": None,
            }
            for n in range(BATCH + 1)
        ]
    )

    sweep_now(events_api, bucket)

    assert db["events"].count_documents({"device": porch.id}) == 0


def test_grants_never_confirmed_lose_their_record_after_the_week(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    db["clips"].insert_many(
        [
            {"device": porch.id, "eventId": "stale", "status": "pending", "createdAt": days_ago(8)},
            {"device": porch.id, "eventId": "fresh", "status": "pending", "createdAt": days_ago(1)},
        ]
    )

    sweep_now(events_api, bucket)

    assert event_ids(db, "clips", porch) == {"fresh"}


def test_objects_the_bucket_wont_delete_are_logged_and_the_rows_still_go(
    events_api: TestClient,
    db: Database[dict[str, Any]],
    bucket: MemoryBucket,
    caplog: pytest.LogCaptureFixture,
) -> None:
    porch = a_porch(db)
    an_old_event(db, bucket, porch, "due", days=8)
    bucket.failing_deletes = True

    sweep_now(events_api, bucket)

    assert event_ids(db, "events", porch) == set()
    assert clip_key(porch.device_id, "due") in bucket.objects
    assert f"1 object delete(s) failed for {porch.device_id}" in caplog.text


class _LeaseTaken:
    """Redis, where another copy already holds the lease."""

    async def set(self, *args: object, **kwargs: object) -> None:
        return None


def test_only_the_copy_holding_the_lease_sweeps(
    events_api: TestClient, db: Database[dict[str, Any]], bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    an_old_event(db, bucket, porch, "due", days=8)
    elsewhere = replace(resources_of(events_api), leases=Leases(cast(RedisCluster, _LeaseTaken())))
    portal = events_api.portal
    assert portal is not None

    portal.call(sweep_if_ours, elsewhere, bucket)

    assert event_ids(db, "events", porch) == {"due"}
