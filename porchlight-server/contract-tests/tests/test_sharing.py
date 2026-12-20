"""Sharing a doorbell: the owner makes a share code, others join with it as
members, and the owner decides who stays.

A share code makes you a member, never an owner (owners come only from the
claim code on the unit). It exists only when the owner asks for one, a new
one replaces the old, and revoking it stops new joins without removing
anyone. Members see the doorbell and set their own alerts; the owner alone
renames it, deletes it, hands out codes and removes people.
"""

import re

import pytest

from harness.api import api, expect, expect_error
from harness.app import join, new_doorbell, new_share_code, shared_doorbell, user_id_of
from harness.doorbell_json import check_shape

SHARE_CODE_PATTERN = re.compile(r"PORCH-[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{6}")


def doorbell_at(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}"


def share_code_of(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}/share-code"


def members_of(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}/members"


def member_of(doorbell_id: str, user_id: str) -> str:
    return f"/api/devices/{doorbell_id}/members/{user_id}"


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def member(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def stranger(people):
    return people.sign_up()


def test_a_share_code_is_made_on_demand_and_a_new_one_replaces_it(owner, member):
    doorbell_id = new_doorbell(owner)

    first = expect(api(owner).post(share_code_of(doorbell_id)), 200)["device"]["shareCode"]
    second = new_share_code(owner, doorbell_id)

    assert SHARE_CODE_PATTERN.fullmatch(first)
    assert second != first
    expect(join(member, first), 404)
    expect(join(member, second), 201)


def test_joining_with_the_code_makes_you_a_member(owner, member):
    doorbell_id = new_doorbell(owner)
    code = new_share_code(owner, doorbell_id)

    device = expect(join(member, code), 201)["device"]

    assert device["_id"] == doorbell_id
    assert device["role"] == "member"
    check_shape(device)
    # The code is the key to the doorbell; only the owner holds it.
    assert "shareCode" not in device
    assert doorbell_id in [d["_id"] for d in expect(api(member).get("/api/devices"), 200)["devices"]]


def test_joining_twice_is_fine(owner, member):
    """A double-tapped button or a retried request gets the same membership, not an error."""
    code = new_share_code(owner, new_doorbell(owner))
    expect(join(member, code), 201)

    body = expect(join(member, code), 200)

    assert body["alreadyMember"] is True
    assert body["device"]["role"] == "member"


def test_the_code_can_be_typed_loosely(owner, member):
    code = new_share_code(owner, new_doorbell(owner))
    # "PORCH-AB3DEF" typed as "ab3 def": no prefix, lower case, a space.
    body = code.removeprefix("PORCH-").lower()

    expect(join(member, f"{body[:3]} {body[3:]}"), 201)


def test_an_empty_code_is_400_and_an_unknown_one_is_404(member):
    expect_error(join(member, ""), 400)
    expect_error(join(member, "PORCH-ZZZZZZ"), 404)


def test_revoking_the_code_stops_new_joins_but_keeps_members(owner, member, stranger):
    """Revoking stops new joins; people who already joined stay until the owner removes them."""
    doorbell_id = new_doorbell(owner)
    code = new_share_code(owner, doorbell_id)
    expect(join(member, code), 201)

    device = expect(api(owner).delete(share_code_of(doorbell_id)), 200)["device"]

    assert "shareCode" not in device
    expect(join(stranger, code), 404)
    expect(api(member).get(doorbell_at(doorbell_id)), 200)


def test_a_member_can_set_the_time_zone_but_not_the_owners_settings(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    for body in [{"name": "Mine now"}, {"location": "Hall"}, {"autoUpdate": False}]:
        expect_error(api(member).patch(doorbell_at(doorbell_id), json=body), 403)

    answer = api(member).patch(doorbell_at(doorbell_id), json={"timeZone": "Asia/Jerusalem"})
    assert expect(answer, 200)["device"]["timeZone"] == "Asia/Jerusalem"


def test_a_member_cannot_delete_the_doorbell_or_hand_out_codes(owner, member):
    """403, not 404: the member can see the doorbell, so there's nothing to
    hide, only a permission to deny."""
    doorbell_id = shared_doorbell(owner, member)

    expect_error(api(member).delete(doorbell_at(doorbell_id)), 403)
    expect(api(member).post(share_code_of(doorbell_id)), 403)
    expect(api(member).delete(share_code_of(doorbell_id)), 403)
    expect(api(member).get(doorbell_at(doorbell_id)), 200)


def test_notification_settings_are_per_person(owner, member):
    """Your alerts are yours: a member turning theirs off leaves the owner's alone."""
    doorbell_id = shared_doorbell(owner, member)

    answer = api(member).patch(f"{doorbell_at(doorbell_id)}/preferences", json={"notifMotion": False})

    assert expect(answer, 200)["device"]["notifMotion"] is False
    assert expect(api(owner).get(doorbell_at(doorbell_id)), 200)["device"]["notifMotion"] is True


def test_the_member_list_shows_everyone_in_the_order_they_joined(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    members = expect(api(owner).get(members_of(doorbell_id)), 200)["members"]

    assert [m["email"] for m in members] == [owner.email, member.email]
    assert [m["name"] for m in members] == [owner.name, member.name]
    assert [m["role"] for m in members] == ["owner", "member"]
    assert [m["isYou"] for m in members] == [True, False]
    assert members[0]["userId"] == user_id_of(owner)
    assert members[1]["joinedAt"]
    as_member = expect(api(member).get(members_of(doorbell_id)), 200)["members"]
    assert [m["isYou"] for m in as_member] == [False, True]


def test_the_owner_removes_a_member(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    expect(api(owner).delete(member_of(doorbell_id, user_id_of(member))), 204)

    expect(api(member).get(doorbell_at(doorbell_id)), 404)
    members = expect(api(owner).get(members_of(doorbell_id)), 200)["members"]
    assert [m["email"] for m in members] == [owner.email]


def test_a_member_leaves(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    expect(api(member).delete(member_of(doorbell_id, user_id_of(member))), 204)

    expect(api(member).get(doorbell_at(doorbell_id)), 404)


def test_a_member_cannot_remove_the_owner(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    expect_error(api(member).delete(member_of(doorbell_id, user_id_of(owner))), 403)


def test_the_owner_cannot_leave(owner):
    """The doorbell would be left with nobody to manage or delete it; deleting it is the way out."""
    doorbell_id = new_doorbell(owner)

    expect_error(api(owner).delete(member_of(doorbell_id, user_id_of(owner))), 409)


def test_removing_someone_who_is_not_a_member_is_404(owner, stranger):
    doorbell_id = new_doorbell(owner)

    expect(api(owner).delete(member_of(doorbell_id, user_id_of(stranger))), 404)
    expect(api(owner).delete(member_of(doorbell_id, "banana")), 404)


def test_strangers_see_nothing(owner, member, stranger):
    doorbell_id = shared_doorbell(owner, member)

    expect(api(stranger).get(doorbell_at(doorbell_id)), 404)
    expect(api(stranger).get(members_of(doorbell_id)), 404)
    expect(api(stranger).post(share_code_of(doorbell_id)), 404)


def test_deleting_the_doorbell_ends_it_for_everyone(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    expect(api(owner).delete(doorbell_at(doorbell_id)), 204)

    expect(api(member).get(doorbell_at(doorbell_id)), 404)
    assert doorbell_id not in [d["_id"] for d in expect(api(member).get("/api/devices"), 200)["devices"]]


def test_when_the_owner_deletes_their_account_their_doorbells_go(people, member):
    """An account takes its doorbells with it, for everyone they were shared with."""
    leaving = people.sign_up()
    doorbell_id = shared_doorbell(leaving, member)

    expect(api(leaving).delete("/api/auth/me"), 204)

    expect(api(member).get(doorbell_at(doorbell_id)), 404)


def test_when_a_member_deletes_their_account_the_doorbell_stays(people, owner):
    """A member's account going leaves the doorbell, with them gone from it."""
    leaving = people.sign_up()
    doorbell_id = shared_doorbell(owner, leaving)

    expect(api(leaving).delete("/api/auth/me"), 204)

    expect(api(owner).get(doorbell_at(doorbell_id)), 200)
    members = expect(api(owner).get(members_of(doorbell_id)), 200)["members"]
    assert [m["email"] for m in members] == [owner.email]
