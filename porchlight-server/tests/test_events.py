"""Events, in-process, with a real database.

The contract tests pin what Node answers. These add what they can't see from
outside: the stored documents (Node's inbox reader writes the same rows until
it moves), the live news each change makes, and the answers shaped as
Mongoose's toJSON shapes them (empty objects left out).
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pymongo.database import Database

from porchlight.events._events import RETENTION
from porchlight.shared.database import js_time
from tests.helpers import HeardNews, Porch, SignedInAs, a_person, a_porch, new_caller

NODE_FIELDS = {
    "_id", "device", "eventId", "__v", "at", "createdAt", "kindRank", "meta", "receivedAt", "savedAt",
    "savedBy", "updatedAt",
}  # fmt: skip
"""An event's fields as Node's Mongoose writes them (observed on the bench)."""


def on_a_porch(db: Database[dict[str, Any]], signed_in: SignedInAs) -> Porch:
    """A doorbell the caller is on."""
    porch = a_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    return porch


def stored(db: Database[dict[str, Any]], porch: Porch, event_id: str) -> dict[str, Any]:
    found = db["events"].find_one({"device": porch.id, "eventId": event_id})
    assert found is not None, f"no row for {event_id}"
    return found


def minutes_ago(minutes: float) -> str:
    """A time as the doorbell sends one."""
    return js_time(datetime.now(UTC) - timedelta(minutes=minutes))


def to_the_ms(at: datetime) -> datetime:
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


# What's stored, and what's answered


def test_an_event_from_the_app_is_stored_as_nodes_mongoose_stores_it(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = on_a_porch(db, signed_in)
    before = to_the_ms(datetime.now(UTC))

    answer = events_api.post(porch.events, json={"type": "motion"})

    assert answer.status_code == 201
    assert answer.json()["outcome"] == "created"
    event = answer.json()["event"]
    document = stored(db, porch, event["eventId"])
    assert set(document) == NODE_FIELDS
    assert uuid.UUID(document["eventId"]).version == 4
    assert (document["kindRank"], document["__v"], document["meta"]) == (0, 0, {})
    assert (document["savedAt"], document["savedBy"]) == (None, None)
    assert before <= document["at"] <= datetime.now(UTC)
    assert document["createdAt"] == document["updatedAt"]
    # No meta: Mongoose leaves an empty object out of toJSON.
    assert event == {
        "_id": str(document["_id"]),
        "device": str(porch.id),
        "eventId": document["eventId"],
        "at": js_time(document["at"]),
        "receivedAt": js_time(document["receivedAt"]),
        "createdAt": js_time(document["createdAt"]),
        "updatedAt": js_time(document["updatedAt"]),
        "savedAt": None,
        "savedBy": None,
        "type": "motion",
        "expiresAt": js_time(document["receivedAt"] + RETENTION),
    }


@pytest.mark.parametrize(
    "body", [{"type": "ring"}, {"type": "ring", "eventId": None, "at": None}], ids=["left out", "null"]
)
def test_an_id_and_a_time_left_out_or_null_are_made_up(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, body: dict[str, Any]
) -> None:
    porch = on_a_porch(db, signed_in)
    before = to_the_ms(datetime.now(UTC))

    answer = events_api.post(porch.events, json=body)

    assert answer.status_code == 201
    document = stored(db, porch, answer.json()["event"]["eventId"])
    assert before <= document["at"] <= datetime.now(UTC)


def test_the_answer_leaves_out_empty_objects_and_the_row_keeps_them(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = on_a_porch(db, signed_in)
    meta: dict[str, Any] = {"pixels": 2240, "box": {}, "faces": [{"person": "p1", "box": {}}, {}]}

    answer = events_api.post(porch.events, json={"type": "motion", "eventId": "e1", "meta": meta})

    # As Mongoose's minimize: gone at any depth, but kept directly in a list.
    assert answer.json()["event"]["meta"] == {"pixels": 2240, "faces": [{"person": "p1"}, {}]}
    assert stored(db, porch, "e1")["meta"] == meta


@pytest.mark.parametrize(
    "meta",
    [{"$where": "1"}, {"a.b": 1}, {"a": {"$gt": 1}}, [1, 2], "text", {"a": "x" * 3000}],
    ids=["operator", "dotted", "nested operator", "list", "text", "too big"],
)
def test_meta_that_isnt_a_small_plain_object_is_dropped_not_refused(
    events_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    meta: object,
    caplog: pytest.LogCaptureFixture,
) -> None:
    porch = on_a_porch(db, signed_in)

    answer = events_api.post(porch.events, json={"type": "ring", "eventId": "e1", "meta": meta})

    assert answer.status_code == 201
    assert "meta" not in answer.json()["event"]
    assert stored(db, porch, "e1")["meta"] == {}
    assert "meta dropped" in caplog.text


def test_a_ring_after_its_motion_upgrades_the_row_and_keeps_the_earlier_time(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = on_a_porch(db, signed_in)
    walked_up, rang = minutes_ago(2), minutes_ago(1)
    events_api.post(porch.events, json={"type": "motion", "eventId": "e1", "at": walked_up})
    motion = stored(db, porch, "e1")

    answer = events_api.post(porch.events, json={"type": "ring", "eventId": "e1", "at": rang})

    assert answer.status_code == 200
    assert answer.json()["outcome"] == "upgraded"
    assert answer.json()["event"]["type"] == "ring"
    ring = stored(db, porch, "e1")
    assert (ring["_id"], ring["createdAt"]) == (motion["_id"], motion["createdAt"])
    assert ring["kindRank"] == 1
    assert js_time(ring["at"]) == walked_up
    # Arrived again: news to the unread badge.
    assert ring["receivedAt"] >= motion["receivedAt"]


@pytest.mark.parametrize("again", ["ring", "motion"])
def test_the_same_alert_again_or_a_motion_after_its_ring_changes_nothing(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, again: str
) -> None:
    porch = on_a_porch(db, signed_in)
    events_api.post(porch.events, json={"type": "ring", "eventId": "e1"})
    first = stored(db, porch, "e1")

    answer = events_api.post(porch.events, json={"type": again, "eventId": "e1"})

    assert answer.status_code == 200
    assert answer.json()["outcome"] == "duplicate"
    second = stored(db, porch, "e1")
    assert (second["kindRank"], second["receivedAt"], second["at"]) == (1, first["receivedAt"], first["at"])
    assert db["events"].count_documents({"device": porch.id}) == 1


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"type": "live"}, 'Unknown kind "live"'),
        ({}, 'Unknown kind "undefined"'),
        ({"type": ["ring"]}, 'Unknown kind "ring"'),
        ({"type": "ring", "eventId": ""}, "eventId must be a non-empty string"),
        ({"type": "ring", "eventId": "x" * 129}, "eventId must be a non-empty string"),
        ({"type": "ring", "eventId": 7}, "eventId must be a non-empty string"),
        ({"type": "ring", "at": "soon"}, "`at` is not a valid timestamp"),
        ({"type": "ring", "at": ""}, "`at` is not a valid timestamp"),
    ],
)
def test_what_will_still_be_wrong_next_time_is_refused_and_nothing_is_kept(
    events_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    news: HeardNews,
    body: dict[str, Any],
    error: str,
) -> None:
    porch = on_a_porch(db, signed_in)

    answer = events_api.post(porch.events, json=body)

    assert answer.status_code == 400
    assert answer.json() == {"error": error}
    assert db["events"].count_documents({"device": porch.id}) == 0
    assert news.told == []


def test_someone_not_on_the_doorbell_gets_404(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_porch(db)
    a_person(db, porch)  # someone else

    answer = events_api.post(porch.events, json={"type": "ring"})

    assert answer.status_code == 404
    assert answer.json() == {"error": "Device not found"}


# The list


def test_the_list_names_the_visitor_and_has_the_clip_once_its_stored(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = on_a_porch(db, signed_in)
    db["people"].insert_one({"device": porch.id, "personId": "p1", "name": "Noa"})
    meta = {"faces": [{"person": "nobody-known"}, {"person": "p1"}]}
    events_api.post(porch.events, json={"type": "ring", "eventId": "e1", "meta": meta})
    events_api.post(porch.events, json={"type": "motion", "eventId": "e2", "at": minutes_ago(5)})
    db["clips"].insert_many(
        [
            {
                "device": porch.id,
                "eventId": "e1",
                "status": "stored",
                "bytes": 10,
                "durationMs": 1,
                "partial": True,
            },
            {"device": porch.id, "eventId": "e2", "status": "pending", "bytes": None},
        ]
    )

    page = events_api.get(porch.events).json()

    first, second = page["events"]
    assert (first["eventId"], first["visitor"], first["meta"]) == ("e1", "Noa", meta)
    assert first["clip"] == {"durationMs": 1, "partial": True, "bytes": 10}
    assert second["eventId"] == "e2"
    assert "visitor" not in second
    assert "clip" not in second
    assert "meta" not in second


def test_a_row_from_before_the_saved_fields_reads_as_mongoose_reads_it(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = on_a_porch(db, signed_in)
    at = datetime.now(UTC)
    db["events"].insert_one({"device": porch.id, "eventId": "old", "kindRank": 0, "at": at, "receivedAt": at})

    [row] = events_api.get(porch.events).json()["events"]

    assert (row["savedAt"], row["savedBy"], row["type"]) == (None, None, "motion")
    assert "meta" not in row


# Saving


def test_saving_keeps_who_saved_it_and_unsaving_gives_back_the_week(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = on_a_porch(db, signed_in)
    events_api.post(porch.events, json={"type": "ring", "eventId": "e1"})

    saved = events_api.put(f"{porch.events}/e1/saved")

    assert saved.status_code == 200
    event = saved.json()["event"]
    assert event["savedBy"] == {"id": str(signed_in.caller.user_id), "name": "Lior"}
    assert event["expiresAt"] is None
    assert stored(db, porch, "e1")["savedBy"] == {"id": str(signed_in.caller.user_id), "name": "Lior"}

    unsaved = events_api.delete(f"{porch.events}/e1/saved")

    assert unsaved.status_code == 200
    event = unsaved.json()["event"]
    assert (event["savedAt"], event["savedBy"]) == (None, None)
    assert event["expiresAt"] == js_time(stored(db, porch, "e1")["receivedAt"] + RETENTION)


def test_saving_again_keeps_the_first_saver(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = on_a_porch(db, signed_in)
    events_api.post(porch.events, json={"type": "ring", "eventId": "e1"})
    first = events_api.put(f"{porch.events}/e1/saved").json()["event"]

    signed_in.caller = new_caller()
    a_person(db, porch, user_id=signed_in.caller.user_id, name="Noa", role="member")
    again = events_api.put(f"{porch.events}/e1/saved")

    assert again.status_code == 200
    assert again.json()["event"]["savedBy"] == first["savedBy"]
    assert again.json()["event"]["savedAt"] == first["savedAt"]


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_saving_an_event_the_doorbell_doesnt_have_is_404(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, method: str
) -> None:
    porch = on_a_porch(db, signed_in)

    answer = events_api.request(method, f"{porch.events}/nothing/saved")

    assert answer.status_code == 404
    assert answer.json() == {"error": "No such event on this doorbell"}


# Live news


def test_a_new_event_is_news_with_the_row_as_answered(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, news: HeardNews
) -> None:
    porch = on_a_porch(db, signed_in)

    answer = events_api.post(porch.events, json={"type": "motion", "eventId": "e1"})

    assert news.told == [(porch.id, {"type": "event", "event": answer.json()["event"]})]


def test_an_upgrade_is_news_again_and_a_duplicate_is_not(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, news: HeardNews
) -> None:
    porch = on_a_porch(db, signed_in)

    for kind in ("motion", "ring", "ring", "motion"):
        events_api.post(porch.events, json={"type": kind, "eventId": "e1"})

    assert [frame["event"]["type"] for frame in news.frames("event")] == ["motion", "ring"]


def test_the_news_names_the_visitor(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, news: HeardNews
) -> None:
    porch = on_a_porch(db, signed_in)
    db["people"].insert_one({"device": porch.id, "personId": "p1", "name": "Noa"})

    events_api.post(porch.events, json={"type": "ring", "meta": {"faces": [{"person": "p1"}]}})

    [frame] = news.frames("event")
    assert frame["event"]["visitor"] == "Noa"


def test_saving_is_news_only_when_it_changes_something(
    events_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, news: HeardNews
) -> None:
    porch = on_a_porch(db, signed_in)
    events_api.post(porch.events, json={"type": "ring", "eventId": "e1"})

    saved = events_api.put(f"{porch.events}/e1/saved").json()["event"]
    events_api.put(f"{porch.events}/e1/saved")
    unsaved = events_api.delete(f"{porch.events}/e1/saved").json()["event"]
    events_api.delete(f"{porch.events}/e1/saved")

    assert news.frames("event-saved") == [
        {"type": "event-saved", "event": saved},
        {"type": "event-saved", "event": unsaved},
    ]
