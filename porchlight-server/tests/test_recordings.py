"""Recordings from the live view (events/_recordings.py, module 9),
in-process, with a real database: what is stored at each step, field for
field as Node's Mongoose stores it, what the screens are told, and the
limits.

The contract tests (contract-tests/tests/test_recordings.py) pin the
answers Node gives. These add the documents and the news.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient
from pymongo.database import Database

from porchlight.accounts import Caller
from porchlight.events._recordings import GRANTS, NOT_STARTED, NOT_UPLOADED, TOO_LARGE
from tests.helpers import HeardNews, MemoryBucket, SignedInAs, a_person, a_porch


def recordings(porch_id: object) -> str:
    return f"/api/devices/{porch_id}/recordings"


def test_a_recording_is_pending_until_confirmed_then_an_event_dated_from_its_start(
    events_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    bucket: MemoryBucket,
    news: HeardNews,
) -> None:
    porch = a_porch(db)
    user = a_person(db, porch, user_id=signed_in.caller.user_id, name="Lior")

    granted = events_api.post(recordings(porch.id), json={"bytes": 4096, "durationMs": 12_000})

    assert granted.status_code == 201
    body = granted.json()
    assert list(body) == ["eventId", "url", "method", "headers", "expiresAt"]
    assert uuid.UUID(body["eventId"]).version == 4
    clip = db["clips"].find_one({"device": porch.id, "eventId": body["eventId"]})
    assert clip is not None
    assert (clip["status"], clip["bytes"], clip["durationMs"], clip["recordedBy"]) == (
        "pending",
        4096,
        12_000,
        user,
    )
    assert db["events"].count_documents({"device": porch.id}) == 0, "not in Activity until playable"

    bucket.upload(porch.device_id, body["eventId"], 4096)
    confirmed = events_api.post(f"{recordings(porch.id)}/{body['eventId']}/confirm")

    assert confirmed.status_code == 200
    event = confirmed.json()["event"]
    assert event["eventId"] == body["eventId"]
    assert event["type"] == "live"
    assert event["meta"] == {"recordedBy": {"id": str(user), "name": "Lior"}}
    assert event["clip"] == {"durationMs": 12_000, "partial": False, "bytes": 4096}
    stored = db["events"].find_one({"device": porch.id, "eventId": body["eventId"]})
    assert stored is not None
    assert stored["at"] == clip["createdAt"] - timedelta(seconds=12)
    clip = db["clips"].find_one({"_id": clip["_id"]})
    assert clip is not None
    assert clip["status"] == "stored"
    assert isinstance(clip["confirmedAt"], datetime)

    shown = news.frames()
    assert [frame["type"] for frame in shown] == ["event", "clip"]
    assert shown[0]["event"]["eventId"] == body["eventId"]
    assert shown[1] == {"type": "clip", "eventId": body["eventId"], "clip": event["clip"]}


def test_confirming_again_changes_nothing_but_says_it_again(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    event_id = events_api.post(recordings(porch.id), json={"bytes": 10, "durationMs": 1000}).json()["eventId"]
    bucket.upload(porch.device_id, event_id, 10)
    confirm = f"{recordings(porch.id)}/{event_id}/confirm"

    first = events_api.post(confirm).json()
    clip = db["clips"].find_one({"eventId": event_id})
    again = events_api.post(confirm).json()

    # Only the time it was last written moves, as Mongoose's does.
    assert {k for k, v in again["event"].items() if first["event"].get(k) != v} <= {"updatedAt"}
    assert db["events"].count_documents({"device": porch.id}) == 1
    after = db["clips"].find_one({"eventId": event_id})
    assert clip is not None
    assert after is not None
    assert after["confirmedAt"] == clip["confirmedAt"]


def test_a_confirm_before_the_upload_or_of_the_wrong_size_or_by_someone_else_is_refused(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, bucket: MemoryBucket
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    event_id = events_api.post(recordings(porch.id), json={"bytes": 10, "durationMs": 1000}).json()["eventId"]
    confirm = f"{recordings(porch.id)}/{event_id}/confirm"

    answer = events_api.post(confirm)
    assert (answer.status_code, answer.json()) == (409, {"error": NOT_UPLOADED})

    bucket.upload(porch.device_id, event_id, 11)
    answer = events_api.post(confirm)
    assert (answer.status_code, answer.json()) == (
        409,
        {"error": "Uploaded 11 bytes but the recording is 10 - upload again"},
    )

    signed_in.caller = Caller(user_id=a_person(db, porch, role="member"), auth_time=datetime.now(UTC))
    answer = events_api.post(confirm)
    assert (answer.status_code, answer.json()) == (404, {"error": NOT_STARTED})
    assert db["events"].count_documents({"device": porch.id}) == 0


def test_too_large_and_too_many_are_refused_before_anything_is_stored(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)

    answer = events_api.post(recordings(porch.id), json={"bytes": 100 * 1024 * 1024 + 1, "durationMs": 1000})
    assert (answer.status_code, answer.json()) == (413, {"error": TOO_LARGE})

    for _ in range(GRANTS):
        assert events_api.post(recordings(porch.id), json={"bytes": 1, "durationMs": 1}).status_code == 201
    answer = events_api.post(recordings(porch.id), json={"bytes": 1, "durationMs": 1})
    assert answer.status_code == 429
    assert 0 < int(answer.headers["Retry-After"]) <= 3600
    assert db["clips"].count_documents({"device": porch.id}) == GRANTS
