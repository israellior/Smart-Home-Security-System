"""The faces, in-process, with a real database.

The contract tests pin what Node answers. These add what they can't see from
outside: the stored documents (Node writes the same people, and stores the
doorbell's verdicts on their photos), the list sent to the doorbell and the
live news each change makes, the JavaScript edges of a name, and what
happens when two things happen at once.
"""

import logging
import re
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from porchlight.doorbells._face_routes import NO_STORAGE, TOO_MANY_PHOTOS
from porchlight.doorbells._face_routes import photos as photo_bucket
from porchlight.doorbells._faces import MAX_PHOTO_BYTES, new_id
from porchlight.doorbells._people import People, Photo
from porchlight.doorbells._photos import face_key
from porchlight.shared.database import js_time
from tests.helpers import (
    HeardNews,
    MemoryPhotoBucket,
    Porch,
    RecordingLink,
    SignedInAs,
    a_person,
    a_porch,
    new_caller,
    resources_of,
)

PERSON_FIELDS = ["_id", "device", "personId", "name", "addedBy", "photos", "createdAt", "updatedAt", "__v"]
"""A person's fields, in Mongoose's order (observed on the bench)."""

PHOTO_FIELDS = ["photoId", "bytes", "state", "error", "addedAt"]

AN_ID = re.compile(r"[pf]_[A-Za-z0-9_-]{9}")

CAN_RECOGNISE = {"model": "bench-model", "revision": None, "reportedAt": datetime.now(UTC)}

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 60


def owned_porch(db: Database[dict[str, Any]], signed_in: SignedInAs, **fields: Any) -> Porch:
    """A doorbell the caller owns."""
    porch = a_porch(db, **fields)
    a_person(db, porch, user_id=signed_in.caller.user_id, role="owner")
    return porch


def online_porch(db: Database[dict[str, Any]], signed_in: SignedInAs, **fields: Any) -> Porch:
    """A doorbell the caller owns that is on IoT Core now and can recognise faces."""
    return owned_porch(
        db,
        signed_in,
        connected=True,
        presence={"via": "iot", "version": 1, "at": datetime.now(UTC)},
        faces=CAN_RECOGNISE,
        facesRevision=0,
        **fields,
    )


def add_person(api: TestClient, porch: Porch, name: str = "Ada") -> dict[str, Any]:
    answer = api.post(porch.faces, json={"name": name})
    assert answer.status_code == 201, answer.text
    return answer.json()["person"]


def add_photo(api: TestClient, porch: Porch, person_id: str, photo: bytes = JPEG, kind: str = "image/jpeg"):
    return api.post(f"{porch.faces}/{person_id}/photos", content=photo, headers={"Content-Type": kind})


def stored(db: Database[dict[str, Any]], porch: Porch, person_id: str) -> dict[str, Any]:
    found = db["people"].find_one({"device": porch.id, "personId": person_id})
    assert found is not None, f"no person {person_id}"
    return found


def revision_of(db: Database[dict[str, Any]], porch: Porch) -> int:
    found = db["devices"].find_one({"_id": porch.id})
    assert found is not None
    return found.get("facesRevision", 0)


# What's stored


def test_someone_new_is_stored_as_nodes_mongoose_stores_them(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)

    person = add_person(faces_api, porch, "Ada")

    document = stored(db, porch, person["id"])
    assert list(document) == PERSON_FIELDS
    assert AN_ID.fullmatch(document["personId"])
    assert document["personId"].startswith("p_")
    assert (document["name"], document["photos"], document["__v"]) == ("Ada", [], 0)
    assert document["addedBy"] == signed_in.caller.user_id
    assert document["createdAt"] == document["updatedAt"]
    assert person == {
        "id": document["personId"],
        "name": "Ada",
        "photos": [],
        "createdAt": js_time(document["createdAt"]),
    }


def test_a_photo_is_stored_as_mongoose_pushes_one(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, photos: MemoryPhotoBucket
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)

    answer = add_photo(faces_api, porch, person["id"])

    assert answer.status_code == 201
    document = stored(db, porch, person["id"])
    [photo] = document["photos"]
    assert list(photo) == PHOTO_FIELDS
    assert AN_ID.fullmatch(photo["photoId"])
    assert photo["photoId"].startswith("f_")
    assert (photo["bytes"], photo["state"], photo["error"]) == (len(JPEG), "pending", None)
    # Mongoose's version key goes up with every change to the photos.
    assert document["__v"] == 1
    assert document["updatedAt"] >= photo["addedAt"]
    assert photos.objects[face_key(porch.device_id, person["id"], photo["photoId"])] == JPEG
    assert answer.json()["person"]["photos"] == [
        {"id": photo["photoId"], "state": "pending", "error": None, "addedAt": js_time(photo["addedAt"])}
    ]


def test_taking_a_photo_away_counts_as_a_change_and_empties_the_bucket(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, photos: MemoryPhotoBucket
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    first = add_photo(faces_api, porch, person["id"]).json()["person"]["photos"][0]["id"]
    second = add_photo(faces_api, porch, person["id"]).json()["person"]["photos"][1]["id"]

    answer = faces_api.delete(f"{porch.faces}/{person['id']}/photos/{first}")

    assert answer.status_code == 200
    assert [p["id"] for p in answer.json()["person"]["photos"]] == [second]
    document = stored(db, porch, person["id"])
    assert [p["photoId"] for p in document["photos"]] == [second]
    assert document["__v"] == 3
    assert list(photos.objects) == [face_key(porch.device_id, person["id"], second)]


def test_a_rename_is_not_a_change_to_the_photos(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, link: RecordingLink
) -> None:
    porch = online_porch(db, signed_in)
    person = add_person(faces_api, porch)
    add_photo(faces_api, porch, person["id"])
    before = stored(db, porch, person["id"])
    sent_before = len(link.published)

    answer = faces_api.patch(f"{porch.faces}/{person['id']}", json={"name": "  Ada   King "})

    assert answer.status_code == 200
    assert answer.json()["person"]["name"] == "Ada King"
    after = stored(db, porch, person["id"])
    assert (after["name"], after["__v"]) == ("Ada King", before["__v"])
    assert after["updatedAt"] > before["updatedAt"]
    # The doorbell never knew the name.
    assert len(link.published) == sent_before


def test_renaming_to_the_same_name_writes_nothing(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    """As Mongoose's save of an unchanged document: not even updatedAt."""
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch, "Ada")
    before = stored(db, porch, person["id"])

    assert faces_api.patch(f"{porch.faces}/{person['id']}", json={"name": " Ada "}).status_code == 200

    assert stored(db, porch, person["id"])["updatedAt"] == before["updatedAt"]


def test_ids_are_random_and_short() -> None:
    made = {new_id("p") for _ in range(200)}

    assert len(made) == 200
    assert all(AN_ID.fullmatch(each) for each in made)


# Names, as JavaScript reads them


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("\u00a0Ada\u2003 \tKing\ufeff", "Ada King"),
        ("Ada\u2028King", "Ada King"),
        ("\u200bAda", "\u200bAda"),  # a zero-width space isn't whitespace to JavaScript
    ],
)
def test_a_name_is_trimmed_and_single_spaced_as_javascript_does(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, given: str, kept: str
) -> None:
    porch = owned_porch(db, signed_in)

    assert add_person(faces_api, porch, given)["name"] == kept


@pytest.mark.parametrize(
    ("name", "status"),
    [("x" * 60, 201), ("x" * 61, 400), ("😀" * 30, 201), ("😀" * 30 + "x", 400)],
    ids=["60", "61", "30 emoji", "30 emoji and one"],
)
def test_sixty_is_counted_as_javascript_counts(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, name: str, status: int
) -> None:
    porch = owned_porch(db, signed_in)

    assert faces_api.post(porch.faces, json={"name": name}).status_code == status


@pytest.mark.parametrize("body", [{"name": 7}, {"name": "   "}, {}, ["Ada"], "Ada", None])
def test_a_name_that_is_not_one_is_400(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, body: object
) -> None:
    porch = owned_porch(db, signed_in)

    answer = faces_api.post(porch.faces, json=body)

    assert (answer.status_code, answer.json()) == (400, {"error": "A name of 1 to 60 characters"})
    assert db["people"].count_documents({"device": porch.id}) == 0


# Who may


def test_members_see_who_is_known_but_only_the_owner_changes_it(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    add_photo(faces_api, porch, person["id"])
    photo = stored(db, porch, person["id"])["photos"][0]["photoId"]
    member = new_caller()
    a_person(db, porch, user_id=member.user_id, role="member")
    signed_in.caller = member

    assert faces_api.get(porch.faces).status_code == 200
    assert faces_api.get(f"{porch.faces}/{person['id']}/photos/{photo}").status_code == 200
    for refused in (
        faces_api.post(porch.faces, json={"name": "Eve"}),
        faces_api.patch(f"{porch.faces}/{person['id']}", json={"name": "Eve"}),
        faces_api.delete(f"{porch.faces}/{person['id']}"),
        add_photo(faces_api, porch, person["id"]),
        faces_api.delete(f"{porch.faces}/{person['id']}/photos/{photo}"),
    ):
        assert (refused.status_code, refused.json()) == (
            403,
            {"error": "Only the doorbell owner can do that"},
        )


def test_strangers_get_404_not_403(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    signed_in.caller = new_caller()

    assert faces_api.get(porch.faces).status_code == 404
    assert faces_api.patch(f"{porch.faces}/{person['id']}", json={"name": "Eve"}).status_code == 404


@pytest.mark.parametrize("person_id", ["p_nobody123", "has space", "x" * 33])
def test_someone_not_known_here_is_404(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, person_id: str
) -> None:
    porch = owned_porch(db, signed_in)

    answer = faces_api.patch(f"{porch.faces}/{person_id}", json={"name": "Ada"})

    assert (answer.status_code, answer.json()) == (404, {"error": "Person not found"})


def test_someone_known_on_another_doorbell_is_404_here(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    mine, other = owned_porch(db, signed_in), owned_porch(db, signed_in)
    person = add_person(faces_api, other)

    assert faces_api.delete(f"{mine.faces}/{person['id']}").status_code == 404
    assert db["people"].count_documents({"personId": person["id"]}) == 1


# Photos


@pytest.mark.parametrize(
    ("photo", "kind", "error"),
    [
        (b"GIF89a" + b"0" * 100, "image/jpeg", "That is not a JPEG"),
        (b"\xff\xd8", "image/jpeg", "That is not a JPEG"),
        (b"", "image/jpeg", "Send the photo as image/jpeg"),
        (JPEG, "image/png", "Send the photo as image/jpeg"),
        (b'{"photo": "base64..."}', "application/json", "Send the photo as image/jpeg"),
    ],
    ids=["a GIF", "too short", "empty", "sent as PNG", "sent as JSON"],
)
def test_a_photo_that_is_not_a_jpeg_is_400(
    faces_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    photos: MemoryPhotoBucket,
    photo: bytes,
    kind: str,
    error: str,
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)

    answer = add_photo(faces_api, porch, person["id"], photo, kind)

    assert (answer.status_code, answer.json()) == (400, {"error": error})
    assert stored(db, porch, person["id"])["photos"] == []
    assert photos.objects == {}


@pytest.mark.parametrize("kind", ["IMAGE/JPEG", "image/jpeg; charset=binary"])
def test_the_type_is_read_as_express_reads_it(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, kind: str
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)

    assert add_photo(faces_api, porch, person["id"], kind=kind).status_code == 201


def test_200_kib_is_the_largest_photo_and_one_byte_more_is_413(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    largest = JPEG + b"\x00" * (MAX_PHOTO_BYTES - len(JPEG))

    assert add_photo(faces_api, porch, person["id"], largest).status_code == 201
    too_big = add_photo(faces_api, porch, person["id"], largest + b"\x00")

    assert too_big.status_code == 413
    assert len(stored(db, porch, person["id"])["photos"]) == 1


def test_only_the_photo_route_takes_the_larger_body(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)

    answer = faces_api.post(porch.faces, json={"name": "Ada", "padding": "x" * 150_000})

    assert answer.status_code == 413


def test_twenty_photos_of_one_person_at_most(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, photos: MemoryPhotoBucket
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    for _ in range(20):
        assert add_photo(faces_api, porch, person["id"]).status_code == 201

    refused = add_photo(faces_api, porch, person["id"])

    assert (refused.status_code, refused.json()) == (409, {"error": TOO_MANY_PHOTOS})
    assert len(photos.objects) == 20


def test_the_last_place_goes_to_one_upload_when_two_arrive_at_once(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, photos: MemoryPhotoBucket
) -> None:
    """Node counts, then saves, so both could get the 20th place. Here the
    write takes it: the other upload is told 409 and its photo leaves the
    bucket."""
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    for _ in range(19):
        add_photo(faces_api, porch, person["id"])

    def another_upload_lands() -> None:
        photos.on_put = None
        db["people"].update_one(
            {"device": porch.id, "personId": person["id"]},
            {"$push": {"photos": {"photoId": "f_otherxxxx", "bytes": 1, "state": "pending", "error": None}}},
        )

    photos.on_put = another_upload_lands
    refused = add_photo(faces_api, porch, person["id"])

    assert (refused.status_code, refused.json()) == (409, {"error": TOO_MANY_PHOTOS})
    assert len(stored(db, porch, person["id"])["photos"]) == 20
    assert len(photos.objects) == 19


def test_a_person_deleted_during_an_upload_is_404(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, photos: MemoryPhotoBucket
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)

    def deleted_meanwhile() -> None:
        db["people"].delete_one({"personId": person["id"]})

    photos.on_put = deleted_meanwhile

    answer = add_photo(faces_api, porch, person["id"])

    assert (answer.status_code, answer.json()) == (404, {"error": "Person not found"})
    assert photos.objects == {}


def test_a_doorbell_without_hardware_takes_no_photos(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    db["devices"].update_one({"_id": porch.id}, {"$unset": {"deviceId": ""}})
    person = add_person(faces_api, porch)

    answer = add_photo(faces_api, porch, person["id"])

    assert (answer.status_code, answer.json()) == (503, {"error": NO_STORAGE})
    assert stored(db, porch, person["id"])["photos"] == []


def test_without_a_bucket_photos_are_503(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    cast(FastAPI, faces_api.app).dependency_overrides[photo_bucket] = lambda: None

    assert add_photo(faces_api, porch, person["id"]).status_code == 503
    assert faces_api.get(f"{porch.faces}/{person['id']}/photos/f_abcdefghi").status_code == 503


def test_a_photo_link_is_the_buckets(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    photo = add_photo(faces_api, porch, person["id"]).json()["person"]["photos"][0]["id"]

    answer = faces_api.get(f"{porch.faces}/{person['id']}/photos/{photo}")

    assert answer.json() == {
        "url": f"https://photos.example/{face_key(porch.device_id, person['id'], photo)}?for=2h"
    }
    assert faces_api.get(f"{porch.faces}/{person['id']}/photos/f_notthere").json() == {
        "error": "Photo not found"
    }


def test_removing_someone_empties_the_bucket_of_them(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, photos: MemoryPhotoBucket
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    kept = add_person(faces_api, porch, "Grace")
    for each in (person, person, kept):
        add_photo(faces_api, porch, each["id"])

    assert faces_api.delete(f"{porch.faces}/{person['id']}").status_code == 204

    assert db["people"].count_documents({"device": porch.id}) == 1
    assert [key.split("/")[2] for key in photos.objects] == [kept["id"]]


def test_photos_the_bucket_wont_delete_are_logged(
    faces_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    photos: MemoryPhotoBucket,
    caplog: pytest.LogCaptureFixture,
) -> None:
    porch = owned_porch(db, signed_in)
    person = add_person(faces_api, porch)
    add_photo(faces_api, porch, person["id"])
    photos.failing_deletes = True

    with caplog.at_level(logging.ERROR):
        assert faces_api.delete(f"{porch.faces}/{person['id']}").status_code == 204

    assert "1 photo(s) of a deleted person left in the bucket" in caplog.text
    assert db["people"].count_documents({"device": porch.id}) == 0


def test_a_doorbell_knows_ten_people_at_most(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    for n in range(10):
        add_person(faces_api, porch, f"Person {n}")

    answer = faces_api.post(porch.faces, json={"name": "Eleventh"})

    assert (answer.status_code, answer.json()) == (409, {"error": "A doorbell can know at most 10 people."})


# The list, and the doorbell


def test_the_list_says_whether_the_doorbell_has_it(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in, facesRevision=3, faces={"model": "m", "revision": 3})
    first, second = add_person(faces_api, porch, "First"), add_person(faces_api, porch, "Second")

    answer = faces_api.get(porch.faces).json()

    assert [p["id"] for p in answer["people"]] == [first["id"], second["id"]]
    assert answer["revision"] == 3
    assert answer["doorbell"] == {"canRecognise": True, "applied": True}
    assert answer["limits"] == {"people": 10, "photos": 20, "photoBytes": 204800}


@pytest.mark.parametrize(
    ("fields", "doorbell"),
    [
        ({}, {"canRecognise": False, "applied": False}),
        ({"faces": None}, {"canRecognise": False, "applied": False}),
        ({"faces": {"model": "m", "revision": None}}, {"canRecognise": True, "applied": False}),
        ({"faces": {"model": "m", "revision": 0}}, {"canRecognise": True, "applied": True}),
        (
            {"faces": {"model": "m", "revision": 1}, "facesRevision": 2},
            {"canRecognise": True, "applied": False},
        ),
    ],
)
def test_applied_means_the_doorbell_reported_the_current_revision(
    faces_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    fields: dict[str, Any],
    doorbell: dict[str, bool],
) -> None:
    porch = owned_porch(db, signed_in, **fields)

    assert faces_api.get(porch.faces).json()["doorbell"] == doorbell


def test_a_new_photo_raises_the_revision_tells_the_screens_and_sends_the_list(
    faces_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    news: HeardNews,
    link: RecordingLink,
) -> None:
    porch = online_porch(db, signed_in)
    before = db["devices"].find_one({"_id": porch.id})
    assert before is not None
    person = add_person(faces_api, porch)
    # Someone new without photos teaches the doorbell nothing.
    assert (revision_of(db, porch), link.published) == (0, [])

    photo = add_photo(faces_api, porch, person["id"]).json()["person"]["photos"][0]["id"]

    after = db["devices"].find_one({"_id": porch.id})
    assert after is not None
    assert after["facesRevision"] == 1
    assert after["updatedAt"] > before["updatedAt"]
    assert news.told == [(porch.id, {"type": "faces-changed", "revision": 1})]
    url = f"https://photos.example/{face_key(porch.device_id, person['id'], photo)}?for=2h"
    assert link.published == [
        (
            f"porchlight/{porch.device_id}/down/faces-sync",
            {
                "type": "faces-sync",
                "revision": 1,
                "part": 1,
                "parts": 1,
                "people": [{"id": person["id"], "photos": [{"id": photo, "url": url}]}],
            },
        )
    ]


def test_the_list_leaves_out_photos_the_doorbell_could_never_use(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, link: RecordingLink
) -> None:
    porch = online_porch(db, signed_in)
    person = add_person(faces_api, porch)
    db["people"].update_one(
        {"personId": person["id"]},
        {
            "$set": {
                "photos": [
                    {"photoId": "f_noface000", "bytes": 1, "state": "failed", "error": "no face"},
                    {"photoId": "f_download0", "bytes": 1, "state": "failed", "error": "could not download"},
                    {"photoId": "f_usable000", "bytes": 1, "state": "ok", "error": None},
                ]
            }
        },
    )

    add_photo(faces_api, porch, person["id"])

    [sent] = link.to(porch.device_id)
    sent_ids = [photo["id"] for photo in sent["people"][0]["photos"]]
    assert sent_ids[:2] == ["f_download0", "f_usable000"]
    assert "f_noface000" not in sent_ids


def test_the_list_goes_one_person_per_message(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, link: RecordingLink
) -> None:
    porch = online_porch(db, signed_in)
    people = [add_person(faces_api, porch, name) for name in ("Ada", "Grace", "Hedy")]
    for person in people:
        add_photo(faces_api, porch, person["id"])
    link.published.clear()

    faces_api.delete(f"{porch.faces}/{people[1]['id']}")

    sent = link.to(porch.device_id)
    assert [(m["part"], m["parts"], m["revision"]) for m in sent] == [(1, 2, 4), (2, 2, 4)]
    assert [m["people"][0]["id"] for m in sent] == [people[0]["id"], people[2]["id"]]


def test_removing_the_last_person_sends_an_empty_list(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, link: RecordingLink
) -> None:
    porch = online_porch(db, signed_in)
    person = add_person(faces_api, porch)
    link.published.clear()

    faces_api.delete(f"{porch.faces}/{person['id']}")

    assert link.to(porch.device_id) == [
        {"type": "faces-sync", "revision": 1, "part": 1, "parts": 1, "people": []}
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {"connected": False},
        {"presence": {"via": "ws"}},
        {"faces": None},
    ],
    ids=["offline", "connected by the old socket", "can't recognise"],
)
def test_a_doorbell_that_cant_take_the_list_is_sent_nothing_but_the_screens_hear(
    faces_api: TestClient,
    db: Database[dict[str, Any]],
    signed_in: SignedInAs,
    news: HeardNews,
    link: RecordingLink,
    fields: dict[str, Any],
) -> None:
    porch = online_porch(db, signed_in)
    db["devices"].update_one({"_id": porch.id}, {"$set": fields})
    person = add_person(faces_api, porch)

    assert add_photo(faces_api, porch, person["id"]).status_code == 201

    assert link.published == []
    assert news.frames("faces-changed") == [{"type": "faces-changed", "revision": 1}]


# The repository on its own


def test_a_full_person_refuses_a_photo_in_the_write(
    faces_api: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = owned_porch(db, signed_in)
    person_id = add_person(faces_api, porch)["id"]
    people = People(resources_of(faces_api).db)
    portal = faces_api.portal
    assert portal is not None
    person = portal.call(people.find, porch.id, person_id)
    assert person is not None
    photo = Photo(photo_id="f_abcdefghi", bytes=1, state="pending", error=None, added_at=None)

    assert portal.call(lambda: people.add_photo(person, photo, at_most=1)) is not None
    assert portal.call(lambda: people.add_photo(person, photo, at_most=1)) is None


def test_the_index_is_nodes_and_an_id_is_unique_on_its_doorbell_only(
    faces_api: TestClient, db: Database[dict[str, Any]]
) -> None:
    people = People(resources_of(faces_api).db)
    portal = faces_api.portal
    assert portal is not None
    first, second = ObjectId(), ObjectId()

    for device in (first, second):
        portal.call(
            lambda d=device: people.create(d, person_id="p_samesame1", name="Ada", added_by=ObjectId())
        )

    assert db["people"].count_documents({"personId": "p_samesame1"}) == 2
    assert db["people"].index_information()["device_1_personId_1"]["unique"] is True
    with pytest.raises(DuplicateKeyError):
        portal.call(lambda: people.create(first, person_id="p_samesame1", name="Eve", added_by=ObjectId()))
