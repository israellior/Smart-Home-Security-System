"""/api/devices/{id}/faces: the people a doorbell knows by face.

The app keeps the list, the names and the photos; the doorbell gets the list
over its own connection, codes the photos itself, and says per photo whether
it could use it. That side (the list it is sent, its verdicts, the
recognised visitor's name in Activity) goes through the doorbell's
connection and is tested with /signal. Here: what the app does.

Every member sees who is known. Only the owner adds, renames or removes
anyone, or adds photos: a face is the most personal thing the app holds.
Photos arrive as the raw JPEG body.

Not tested, because nothing calls them: deleting one photo and getting a
link to one (DELETE and GET .../photos/{photoId}). The doorbell gets its
links inside the list.
"""

import re
import secrets

import httpx
import pytest

from harness.api import api, expect, expect_error
from harness.app import claimed_doorbell, new_doorbell, shared_doorbell
from harness.people import Person

MAX_PEOPLE = 10
MAX_PHOTOS = 20
MAX_PHOTO_BYTES = 200 * 1024
AN_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
"""What the doorbell is sent and says back; it logs them, so short and plain."""


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def member(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def stranger(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def porch(owner, member):
    """A doorbell with hardware, which photos need. It knows at most ten
    people, so the tests here add five between them."""
    return claimed_doorbell(owner, member)


def faces_of(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}/faces"


def known(person: Person, doorbell_id: str) -> dict:
    return expect(api(person).get(faces_of(doorbell_id)), 200)


def add_person(owner: Person, doorbell_id: str, name: str = "Ada") -> dict:
    return expect(api(owner).post(faces_of(doorbell_id), json={"name": name}), 201)["person"]


def jpeg(size: int = 2048) -> bytes:
    """JPEG's first bytes and then anything: the server checks only the
    start, and the doorbell judges the picture."""
    return b"\xff\xd8\xff\xe0" + secrets.token_bytes(size - 4)


def add_photo(
    owner: Person, doorbell_id: str, person_id: str, body: bytes, kind: str = "image/jpeg"
) -> httpx.Response:
    path = f"{faces_of(doorbell_id)}/{person_id}/photos"
    return api(owner).post(path, content=body, headers={"Content-Type": kind})


def photos_of(owner: Person, doorbell_id: str, person_id: str) -> list:
    people = known(owner, doorbell_id)["people"]
    return next(p for p in people if p["id"] == person_id)["photos"]


def test_a_doorbell_starts_knowing_nobody(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    faces = known(member, doorbell_id)

    assert faces["people"] == []
    assert faces["limits"]["people"] == MAX_PEOPLE
    assert faces["limits"]["photos"] == MAX_PHOTOS
    # Its doorbell hasn't said it can recognise anyone (that comes with its hello).
    assert faces["doorbell"]["canRecognise"] is False


def test_the_owner_adds_someone_by_name(owner):
    doorbell_id = new_doorbell(owner)

    person = add_person(owner, doorbell_id, "  Ada   Lovelace  ")

    assert AN_ID.fullmatch(person["id"])
    assert person["name"] == "Ada Lovelace"
    assert person["photos"] == []
    assert known(owner, doorbell_id)["people"] == [person]


def test_sixty_characters_is_the_longest_name(owner):
    longest = "n" * 60

    assert add_person(owner, new_doorbell(owner), longest)["name"] == longest


@pytest.mark.parametrize(
    "body",
    [{}, {"name": ""}, {"name": "   "}, {"name": 5}, {"name": "n" * 61}],
    ids=["no name", "empty", "spaces", "a number", "61 characters"],
)
def test_a_name_that_is_not_one_is_400(owner, body):
    doorbell_id = new_doorbell(owner)

    expect_error(api(owner).post(faces_of(doorbell_id), json=body), 400)

    assert known(owner, doorbell_id)["people"] == []


def test_the_list_is_in_the_order_people_were_added(owner):
    doorbell_id = new_doorbell(owner)
    first = add_person(owner, doorbell_id, "First")
    second = add_person(owner, doorbell_id, "Second")

    assert [p["id"] for p in known(owner, doorbell_id)["people"]] == [first["id"], second["id"]]


def test_the_owner_renames_someone(owner):
    doorbell_id = new_doorbell(owner)
    person = add_person(owner, doorbell_id)

    renamed = expect(
        api(owner).patch(f"{faces_of(doorbell_id)}/{person['id']}", json={"name": " Ada  King "}), 200
    )

    assert renamed["person"]["name"] == "Ada King"
    assert known(owner, doorbell_id)["people"][0]["name"] == "Ada King"
    expect_error(api(owner).patch(f"{faces_of(doorbell_id)}/{person['id']}", json={"name": ""}), 400)
    assert known(owner, doorbell_id)["people"][0]["name"] == "Ada King"


def test_the_owner_removes_someone(owner):
    doorbell_id = new_doorbell(owner)
    person = add_person(owner, doorbell_id)

    expect(api(owner).delete(f"{faces_of(doorbell_id)}/{person['id']}"), 204)

    assert known(owner, doorbell_id)["people"] == []
    expect_error(api(owner).delete(f"{faces_of(doorbell_id)}/{person['id']}"), 404)


def test_someone_this_doorbell_does_not_know_is_404(owner):
    doorbell_id = new_doorbell(owner)
    elsewhere = add_person(owner, new_doorbell(owner))

    for person_id in ["p_nobody123", "not.an.id!", elsewhere["id"]]:
        expect_error(api(owner).patch(f"{faces_of(doorbell_id)}/{person_id}", json={"name": "X"}), 404)
        expect_error(api(owner).delete(f"{faces_of(doorbell_id)}/{person_id}"), 404)


def test_a_doorbell_knows_ten_people_at_most(owner):
    doorbell_id = new_doorbell(owner)
    for i in range(MAX_PEOPLE):
        add_person(owner, doorbell_id, f"Person {i}")

    expect_error(api(owner).post(faces_of(doorbell_id), json={"name": "One too many"}), 409)


def test_members_see_who_is_known_but_only_the_owner_changes_it(owner, member, porch):
    person = add_person(owner, porch.id, "Seen by all")
    path = f"{faces_of(porch.id)}/{person['id']}"

    assert person["id"] in [p["id"] for p in known(member, porch.id)["people"]]
    expect_error(api(member).post(faces_of(porch.id), json={"name": "Mine"}), 403)
    expect_error(api(member).patch(path, json={"name": "Renamed"}), 403)
    expect_error(api(member).delete(path), 403)
    expect_error(add_photo(member, porch.id, person["id"], jpeg()), 403)


def test_strangers_get_404(stranger, porch):
    expect_error(api(stranger).get(faces_of(porch.id)), 404)
    expect_error(api(stranger).post(faces_of(porch.id), json={"name": "Me"}), 404)


def test_without_a_token_it_is_401(porch):
    expect(api().get(faces_of(porch.id)), 401)


def test_the_owner_adds_a_photo(owner, porch):
    person = add_person(owner, porch.id, "Photographed")

    answer = expect(add_photo(owner, porch.id, person["id"], jpeg()), 201)["person"]

    [photo] = answer["photos"]
    assert AN_ID.fullmatch(photo["id"])
    # Until the doorbell has coded it and said how that went.
    assert photo["state"] == "pending"
    assert photo["error"] is None
    assert photos_of(owner, porch.id, person["id"]) == answer["photos"]


def test_200_kib_is_the_largest_photo(owner, porch):
    """Over it is refused and nothing is kept. (Node answers 500: the
    body limit's error reaches its catch-all handler. 413 is the right one.)"""
    person = add_person(owner, porch.id, "Large")

    expect(add_photo(owner, porch.id, person["id"], jpeg(MAX_PHOTO_BYTES)), 201)
    too_big = add_photo(owner, porch.id, person["id"], jpeg(MAX_PHOTO_BYTES + 1))

    assert too_big.status_code >= 400
    assert len(photos_of(owner, porch.id, person["id"])) == 1


@pytest.fixture(scope="module")
def sitter(owner, porch):
    """Someone the bad photos are tried on, who should end up with none."""
    return add_person(owner, porch.id, "Sitter")


@pytest.mark.parametrize(
    ("body", "kind"),
    [(b"GIF89a" + b"0" * 100, "image/jpeg"), (b"", "image/jpeg"), (jpeg(), "image/png")],
    ids=["not a JPEG", "empty", "sent as PNG"],
)
def test_a_photo_that_is_not_a_jpeg_is_400(owner, porch, sitter, body, kind):
    expect_error(add_photo(owner, porch.id, sitter["id"], body, kind), 400)

    assert photos_of(owner, porch.id, sitter["id"]) == []


def test_twenty_photos_of_one_person_at_most(owner, porch):
    person = add_person(owner, porch.id, "Twenty")
    for _ in range(MAX_PHOTOS):
        expect(add_photo(owner, porch.id, person["id"], jpeg(64)), 201)

    expect_error(add_photo(owner, porch.id, person["id"], jpeg(64)), 409)


def test_a_doorbell_without_hardware_takes_no_photos(owner):
    """Refused, and nothing kept. (Node answers 503 "storage is not set up",
    which misleads: nothing is wrong with storage, the doorbell has no
    hardware yet. The recordings route says 409 for the same thing.)"""
    doorbell_id = new_doorbell(owner)
    person = add_person(owner, doorbell_id)

    refused = add_photo(owner, doorbell_id, person["id"], jpeg())

    assert refused.status_code >= 400
    assert photos_of(owner, doorbell_id, person["id"]) == []


def test_a_photo_is_sent_as_the_body_not_as_json(owner, porch, sitter):
    """The one route that reads its body raw; JSON is not a photo."""
    path = f"{faces_of(porch.id)}/{sitter['id']}/photos"

    expect_error(api(owner).post(path, json={"photo": "base64..."}), 400)
