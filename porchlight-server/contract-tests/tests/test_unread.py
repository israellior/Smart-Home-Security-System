"""newEventCount in /api/devices: the badge on each doorbell.

Alerts that arrived since you last looked (POST /api/devices/{id}/seen),
each person on their own watermark. "Arrived", not "happened": an alert the
doorbell held through an outage carries an old time but is still news.
Recordings are never news (test_recordings.py).
"""

import pytest

from harness.api import api, expect
from harness.app import claimed_doorbell, join, new_event_count, new_share_code
from harness.clips import ago, alert


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def member(people):
    return people.sign_up()


def look(person, doorbell_id: str) -> None:
    expect(api(person).post(f"/api/devices/{doorbell_id}/seen"), 200)


def test_an_alert_is_new_to_everyone_until_they_look(owner, member):
    porch = claimed_doorbell(owner, member)

    alert(porch.hardware)

    assert new_event_count(owner, porch.id) == 1
    assert new_event_count(member, porch.id) == 1
    look(owner, porch.id)
    assert new_event_count(owner, porch.id) == 0
    assert new_event_count(member, porch.id) == 1


def test_a_ring_upgrading_a_motion_you_had_seen_is_new_again(owner):
    """The button being pressed is news the motion wasn't."""
    porch = claimed_doorbell(owner)
    event_id = alert(porch.hardware, "motion")
    look(owner, porch.id)

    alert(porch.hardware, "ring", event_id=event_id)

    assert new_event_count(owner, porch.id) == 1


def test_an_alert_held_through_an_outage_is_still_new(owner):
    porch = claimed_doorbell(owner)
    look(owner, porch.id)

    alert(porch.hardware, at=ago(hours=2))

    assert new_event_count(owner, porch.id) == 1


def test_nothing_from_before_you_joined_is_new_to_you(owner, member):
    porch = claimed_doorbell(owner)
    alert(porch.hardware)

    expect(join(member, new_share_code(owner, porch.id)), 201)

    assert new_event_count(member, porch.id) == 0
    alert(porch.hardware)
    assert new_event_count(member, porch.id) == 1
