"""PUT and DELETE /api/devices/{id}/events/{eventId}/saved: keeping a row
past the week, or not.

Shared rather than per person: the clip is one object in the bucket for the
whole household, so any member may save or unsave, and the row says who
saved it. Both ways are idempotent, so a double tap is harmless.
"""

import pytest

from harness import event_json
from harness.api import api, expect, expect_error
from harness.app import claimed_doorbell, user_id_of
from harness.clips import alert
from harness.event_json import WEEK, when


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
    return claimed_doorbell(owner, member)


def saved_at(doorbell_id: str, event_id: str) -> str:
    return f"/api/devices/{doorbell_id}/events/{event_id}/saved"


def test_saving_keeps_the_row_and_says_who(member, porch):
    event_id = alert(porch.hardware)

    event = expect(api(member).put(saved_at(porch.id, event_id)), 200)["event"]

    event_json.check_shape(event)
    assert event["eventId"] == event_id
    assert event["savedAt"]
    assert event["savedBy"] == {"id": user_id_of(member), "name": member.name}
    assert event["expiresAt"] is None


def test_saving_again_keeps_the_first_saver(owner, member, porch):
    event_id = alert(porch.hardware)
    first = expect(api(member).put(saved_at(porch.id, event_id)), 200)["event"]

    again = expect(api(owner).put(saved_at(porch.id, event_id)), 200)["event"]

    assert again["savedBy"] == first["savedBy"]
    assert again["savedAt"] == first["savedAt"]


def test_unsaving_brings_back_the_week(owner, member, porch):
    event_id = alert(porch.hardware)
    expect(api(member).put(saved_at(porch.id, event_id)), 200)

    event = expect(api(owner).delete(saved_at(porch.id, event_id)), 200)["event"]

    assert event["savedAt"] is None
    assert event["savedBy"] is None
    assert when(event["expiresAt"]) - when(event["receivedAt"]) == WEEK
    again = expect(api(owner).delete(saved_at(porch.id, event_id)), 200)["event"]
    assert again["savedAt"] is None


def test_an_event_the_doorbell_never_had_is_404(owner, porch):
    expect_error(api(owner).put(saved_at(porch.id, "no-such-event")), 404)
    expect_error(api(owner).delete(saved_at(porch.id, "no-such-event")), 404)


def test_strangers_get_404(stranger, porch):
    event_id = alert(porch.hardware)

    expect_error(api(stranger).put(saved_at(porch.id, event_id)), 404)
