"""/api/devices: the doorbells in someone's app, from adding one to deleting
it. Sharing is test_sharing.py; claiming hardware is test_claim.py.

Someone else's doorbell, a doorbell that's gone and an id that can't exist
all get the same 404, so nobody can find out which doorbells exist.
"""

from datetime import datetime

import pytest

from harness.api import api, expect, expect_error
from harness.app import new_doorbell
from harness.doorbell_json import check_shape

DOORBELLS = "/api/devices"


def doorbell_at(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}"


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def stranger(people):
    return people.sign_up()


def test_a_new_doorbell_has_defaults_and_is_yours(owner):
    device = expect(api(owner).post(DOORBELLS, json={}), 201)["device"]

    assert device["name"] == "Front Door"
    assert device["location"] == ""
    assert device["role"] == "owner"
    assert device["provisioned"] is False
    assert device["status"] == "unprovisioned"
    assert device["autoUpdate"] is True
    assert device["timeZone"] is None
    assert device["notifMotion"] is True
    assert device["notifRing"] is True
    assert device["notifDaily"] is False
    check_shape(device)
    # No share code until the owner asks for one: a code that exists can leak.
    assert "shareCode" not in device


def test_a_name_and_location_are_saved_without_the_spaces_around(owner):
    body = {"name": "  Porch  ", "location": " Back "}

    device = expect(api(owner).post(DOORBELLS, json=body), 201)["device"]

    assert device["name"] == "Porch"
    assert device["location"] == "Back"


def test_forty_characters_is_the_longest_name(owner):
    longest = "n" * 40

    assert expect(api(owner).post(DOORBELLS, json={"name": longest}), 201)["device"]["name"] == longest


@pytest.mark.parametrize(
    "body",
    [{"name": "   "}, {"name": "n" * 41}, {"name": 42}, {"location": "l" * 41}, {"location": True}],
    ids=["blank name", "41-character name", "numeric name", "41-character location", "boolean location"],
)
def test_a_new_doorbell_with_a_bad_name_or_location_is_400(owner, body):
    expect_error(api(owner).post(DOORBELLS, json=body), 400)


def test_the_list_has_your_doorbells_in_the_order_you_added_them(owner):
    """In the order they were added, each with its count of new alerts."""
    first = new_doorbell(owner)
    second = new_doorbell(owner)

    doorbells = expect(api(owner).get(DOORBELLS), 200)["devices"]

    ids = [d["_id"] for d in doorbells]
    assert ids.index(first) < ids.index(second)
    mine = next(d for d in doorbells if d["_id"] == first)
    check_shape(mine)
    assert mine["newEventCount"] == 0
    assert mine["role"] == "owner"


def test_someone_elses_doorbell_is_not_in_your_list(owner, stranger):
    theirs = new_doorbell(owner)

    ids = [d["_id"] for d in expect(api(stranger).get(DOORBELLS), 200)["devices"]]

    assert theirs not in ids


def test_someone_elses_doorbell_is_404(owner, stranger):
    theirs = new_doorbell(owner)

    expect_error(api(stranger).get(doorbell_at(theirs)), 404)


def test_an_id_that_cannot_exist_is_404(owner):
    expect(api(owner).get(doorbell_at("banana")), 404)


def test_the_owner_changes_the_settings(owner):
    doorbell_id = new_doorbell(owner)
    changes = {"name": " Side Gate ", "location": "Garden", "autoUpdate": False, "timeZone": "Europe/London"}

    device = expect(api(owner).patch(doorbell_at(doorbell_id), json=changes), 200)["device"]

    assert device["name"] == "Side Gate"
    assert device["location"] == "Garden"
    assert device["autoUpdate"] is False
    assert device["timeZone"] == "Europe/London"
    assert expect(api(owner).get(doorbell_at(doorbell_id)), 200)["device"]["name"] == "Side Gate"


@pytest.mark.parametrize(
    "body",
    [
        {"name": ""},
        {"name": "n" * 41},
        {"location": 5},
        {"timeZone": "Mars/Olympus"},
        {"location": "Kept?", "autoUpdate": "yes"},
    ],
    ids=["empty name", "41-character name", "numeric location", "unknown time zone", "one good, one bad"],
)
def test_a_bad_change_is_400_and_changes_nothing(owner, body):
    """All checked before any is saved, so a bad field can't leave the good ones half-written."""
    doorbell_id = new_doorbell(owner)

    expect_error(api(owner).patch(doorbell_at(doorbell_id), json=body), 400)

    device = expect(api(owner).get(doorbell_at(doorbell_id)), 200)["device"]
    assert device["name"] == "Front Door"
    assert device["location"] == ""
    assert device["autoUpdate"] is True
    assert device["timeZone"] is None


def test_fields_the_app_may_not_set_are_ignored(owner):
    """Only the hardware reporting in changes these; a client sending them back changes nothing."""
    doorbell_id = new_doorbell(owner)
    sneaky = {
        "connected": True, "status": "online", "provisioned": True, "role": "member", "deviceId": "ct-sneaky",
    }  # fmt: skip

    device = expect(api(owner).patch(doorbell_at(doorbell_id), json=sneaky), 200)["device"]

    assert device["status"] == "unprovisioned"
    assert device["provisioned"] is False
    assert device["role"] == "owner"


def test_notification_settings_change_one_at_a_time(owner):
    doorbell_id = new_doorbell(owner)
    changes = {"notifMotion": False, "notifDaily": True}

    device = expect(api(owner).patch(f"{doorbell_at(doorbell_id)}/preferences", json=changes), 200)["device"]

    assert device["notifMotion"] is False
    assert device["notifRing"] is True
    assert device["notifDaily"] is True
    again = expect(api(owner).get(doorbell_at(doorbell_id)), 200)["device"]
    assert again["notifMotion"] is False
    assert again["notifDaily"] is True


def test_seeing_the_activity_list_moves_your_watermark(owner):
    """ "I've seen the activity list": where "new to you" starts from now on."""
    doorbell_id = new_doorbell(owner)

    seen = expect(api(owner).post(f"{doorbell_at(doorbell_id)}/seen"), 200)["lastSeenAt"]

    assert datetime.fromisoformat(seen)
    assert expect(api(owner).get(doorbell_at(doorbell_id)), 200)["device"]["lastSeenAt"] == seen


def test_a_deleted_doorbell_is_gone(owner):
    doorbell_id = new_doorbell(owner)

    expect(api(owner).delete(doorbell_at(doorbell_id)), 204)

    expect(api(owner).get(doorbell_at(doorbell_id)), 404)
    assert doorbell_id not in [d["_id"] for d in expect(api(owner).get(DOORBELLS), 200)["devices"]]


def test_without_a_token_it_is_401():
    expect(api().get(DOORBELLS), 401)
