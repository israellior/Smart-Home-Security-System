"""The people a doorbell knows, from the doorbell's side.

A doorbell that can recognise faces says so in its hello, with the revision
of the list it last applied. If that is behind, it is sent the list: one
message per person (the whole list can be past MQTT's message size), each
with a link to download every photo. It codes the photos itself and answers
per photo whether it could use it, which the app shows. The app's side
(names, photos, who may change them) is in `test_faces.py`.
"""

import secrets

import httpx
import pytest

from harness.api import api, expect
from harness.app import claimed_doorbell
from harness.doorbell_link import OnTheLink, bring_online
from harness.people import Person
from harness.waiting import eventually

CAN_RECOGNISE = {"model": "bench-model", "revision": None}
"""A hello's faces: the model it codes with, and the revision it has (none yet)."""


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def member(people):
    return people.sign_up()


@pytest.fixture
def porch(owner, member):
    return claimed_doorbell(owner, member)


@pytest.fixture
def recognising(link, owner, porch) -> OnTheLink:
    """The porch online, able to recognise faces, and sent its (empty) list."""
    bell = bring_online(link, porch, owner, faces=CAN_RECOGNISE)
    bell.sent("faces-sync")
    return bell


def faces_of(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}/faces"


def add_person(owner: Person, doorbell_id: str, name: str = "Ada") -> str:
    return expect(api(owner).post(faces_of(doorbell_id), json={"name": name}), 201)["person"]["id"]


def add_photo(owner: Person, doorbell_id: str, person_id: str) -> tuple[str, bytes]:
    photo = b"\xff\xd8\xff\xe0" + secrets.token_bytes(2044)
    answer = api(owner).post(
        f"{faces_of(doorbell_id)}/{person_id}/photos", content=photo, headers={"Content-Type": "image/jpeg"}
    )
    return expect(answer, 201)["person"]["photos"][-1]["id"], photo


def known(person: Person, doorbell_id: str) -> dict:
    return expect(api(person).get(faces_of(doorbell_id)), 200)


def test_a_doorbell_behind_is_sent_the_list_on_its_hello(link, owner, porch):
    bell = bring_online(link, porch, owner, faces=CAN_RECOGNISE)

    sent = bell.sent("faces-sync")

    assert (sent["part"], sent["parts"], sent["people"]) == (1, 1, [])
    assert isinstance(sent["revision"], int)


def test_a_doorbell_with_the_current_list_is_sent_nothing(link, owner, porch):
    current = known(owner, porch.id)["revision"]

    bell = bring_online(link, porch, owner, faces={"model": "bench-model", "revision": current})

    assert bell.all_sent("faces-sync", within=2.0) == []


def test_a_doorbell_that_cannot_recognise_is_never_sent_the_list(link, owner, porch):
    bell = bring_online(link, porch, owner)

    add_photo(owner, porch.id, add_person(owner, porch.id))

    assert bell.all_sent("faces-sync", within=2.0) == []
    assert known(owner, porch.id)["doorbell"] == {"canRecognise": False, "applied": False}


def test_a_photo_added_is_sent_with_a_link_to_it(recognising, owner, porch):
    person_id = add_person(owner, porch.id)

    photo_id, photo = add_photo(owner, porch.id, person_id)

    sent = recognising.sent("faces-sync")
    assert [p["id"] for p in sent["people"]] == [person_id]
    [listed] = sent["people"][0]["photos"]
    assert listed["id"] == photo_id
    assert httpx.get(listed["url"]).content == photo
    assert sent["revision"] == known(owner, porch.id)["revision"]


def test_the_list_comes_one_person_per_message(recognising, owner, porch):
    first = add_person(owner, porch.id, "Ada")
    add_photo(owner, porch.id, first)
    recognising.sent("faces-sync")
    second = add_person(owner, porch.id, "Grace")

    add_photo(owner, porch.id, second)

    parts = [recognising.sent("faces-sync"), recognising.sent("faces-sync")]
    assert {(p["part"], p["parts"]) for p in parts} == {(1, 2), (2, 2)}
    assert {p["people"][0]["id"] for p in parts} == {first, second}
    assert len({p["revision"] for p in parts}) == 1


def test_the_doorbells_verdict_on_each_photo_is_shown(recognising, sockets, owner, member, porch):
    person_id = add_person(owner, porch.id)
    good, _ = add_photo(owner, porch.id, person_id)
    bad, _ = add_photo(owner, porch.id, person_id)
    recognising.sent("faces-sync")
    revision = recognising.sent("faces-sync")["revision"]
    assert known(member, porch.id)["doorbell"] == {"canRecognise": True, "applied": False}
    screen, _ = sockets.browser(member, porch.id)

    recognising.say(
        "faces-status",
        revision=revision,
        photos=[{"id": good, "ok": True}, {"id": bad, "ok": False, "error": "no face"}],
    )

    assert screen.next("faces-changed")["revision"] == revision
    shown = eventually(lambda: known(member, porch.id), lambda k: k["doorbell"]["applied"])
    photos = {p["id"]: (p["state"], p["error"]) for p in shown["people"][0]["photos"]}
    assert photos == {good: ("ok", None), bad: ("failed", "no face")}


def test_a_photo_it_could_never_use_is_not_sent_again(recognising, owner, porch):
    """Only a new photo helps one with no face in it. A download that failed may work next time."""
    person_id = add_person(owner, porch.id)
    unusable, _ = add_photo(owner, porch.id, person_id)
    recognising.sent("faces-sync")
    missed, _ = add_photo(owner, porch.id, person_id)
    revision = recognising.sent("faces-sync")["revision"]
    recognising.say(
        "faces-status",
        revision=revision,
        photos=[
            {"id": unusable, "ok": False, "error": "no face"},
            {"id": missed, "ok": False, "error": "could not download"},
        ],
    )
    eventually(lambda: known(owner, porch.id), lambda k: k["doorbell"]["applied"])

    newest, _ = add_photo(owner, porch.id, person_id)

    sent = recognising.sent("faces-sync")
    assert [p["id"] for p in sent["people"][0]["photos"]] == [missed, newest]


def test_removing_someone_takes_them_off_the_doorbell_and_out_of_the_bucket(recognising, owner, porch):
    person_id = add_person(owner, porch.id)
    add_photo(owner, porch.id, person_id)
    url = recognising.sent("faces-sync")["people"][0]["photos"][0]["url"]

    expect(api(owner).delete(f"{faces_of(porch.id)}/{person_id}"), 204)

    assert recognising.sent("faces-sync")["people"] == []
    assert httpx.get(url).status_code == 404
