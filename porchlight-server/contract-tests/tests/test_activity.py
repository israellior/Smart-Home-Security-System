"""GET /api/devices/{id}/events: a doorbell's Activity list.

What the doorbell saw, newest first by when it happened, a page at a time,
with each row's clip once it's playable. The doorbell owns an event's
identity (its eventId), so hearing about the same event again never makes a
second row, and a motion that turns out to be a ring becomes a ring, never
the other way round. Saving is test_saving.py, the unread badge
test_unread.py, playback test_playback.py, recordings test_recordings.py.
"""

import pytest

from harness import event_json
from harness.api import api, expect, expect_error
from harness.app import activity, claimed_doorbell, event_ids, new_doorbell
from harness.clips import ago, alert, fake_clip
from harness.event_json import WEEK, when

WEEK_MS = int(WEEK.total_seconds() * 1000)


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
    """One doorbell for the tests that look only at their own events."""
    return claimed_doorbell(owner, member)


def find(page, event_id):
    rows = [event for event in page["events"] if event["eventId"] == event_id]
    assert len(rows) == 1, f"{len(rows)} rows for {event_id}"
    return rows[0]


def test_a_doorbell_without_events_has_an_empty_list(owner):
    page = activity(owner, new_doorbell(owner))

    assert page == {"events": [], "nextCursor": None, "retentionMs": WEEK_MS}


def test_a_doorbells_clip_puts_its_alert_in_the_list(owner, porch):
    """The confirm files the event when the alert hasn't arrived on its own."""
    happened = ago(minutes=1)

    event_id = alert(porch.hardware, "motion", at=happened, clip=fake_clip(1024))

    page = activity(owner, porch.id)
    row = find(page, event_id)
    event_json.check_shape(row)
    assert row["type"] == "motion"
    assert when(row["at"]) == happened
    assert row["savedAt"] is None
    assert row["savedBy"] is None
    assert row["clip"] == {"durationMs": 15000, "partial": False, "bytes": 1024}
    # Kept a week from when it arrived, so the app can say when it goes.
    assert when(row["expiresAt"]) - when(row["receivedAt"]) == WEEK
    assert page["retentionMs"] == WEEK_MS


def test_a_clip_cut_short_says_so(owner, porch):
    """A viewer arriving stops the doorbell's recording early; the clip still plays."""
    event_id = alert(porch.hardware, "ring", partial=True)

    assert find(activity(owner, porch.id), event_id)["clip"]["partial"] is True


def test_newest_first_by_when_it_happened_not_by_when_it_arrived(owner):
    """An alert the doorbell held through an outage slots into the hour it belongs to."""
    porch = claimed_doorbell(owner)
    a_minute_ago = alert(porch.hardware, at=ago(minutes=1))
    two_hours_ago = alert(porch.hardware, at=ago(hours=2))
    just_now = alert(porch.hardware, at=ago(seconds=1))

    assert event_ids(activity(owner, porch.id)) == [just_now, a_minute_ago, two_hours_ago]


def test_a_ring_upgrades_the_motion_it_follows_and_keeps_the_earlier_time(owner, porch):
    """The same visit: the motion sensor first, then the button. One row,
    a ring, at the moment the visitor first showed up."""
    first_seen = ago(seconds=30)
    event_id = alert(porch.hardware, "motion", at=first_seen)

    alert(porch.hardware, "ring", event_id=event_id, at=ago(seconds=10))

    row = find(activity(owner, porch.id), event_id)
    assert row["type"] == "ring"
    assert when(row["at"]) == first_seen


def test_a_motion_never_downgrades_a_ring(owner, porch):
    """After an outage the two can arrive in either order."""
    event_id = alert(porch.hardware, "ring")

    alert(porch.hardware, "motion", event_id=event_id)

    assert find(activity(owner, porch.id), event_id)["type"] == "ring"


def test_the_same_alert_twice_is_one_row(owner, porch):
    """The doorbell resends until it's acknowledged; an hour offline mustn't become an hour of rows."""
    event_id = alert(porch.hardware, "motion")

    alert(porch.hardware, "motion", event_id=event_id)

    find(activity(owner, porch.id), event_id)


def test_pages_follow_on_with_the_cursor(owner):
    porch = claimed_doorbell(owner)
    oldest = alert(porch.hardware, at=ago(minutes=3))
    middle = alert(porch.hardware, at=ago(minutes=2))
    newest = alert(porch.hardware, at=ago(minutes=1))

    first = activity(owner, porch.id, limit=2)
    second = activity(owner, porch.id, limit=2, before=first["nextCursor"])

    assert event_ids(first) == [newest, middle]
    assert first["nextCursor"]
    assert event_ids(second) == [oldest]
    assert second["nextCursor"] is None


def test_a_cursor_that_is_not_one_is_400(owner):
    doorbell_id = new_doorbell(owner)

    expect_error(api(owner).get(f"/api/devices/{doorbell_id}/events", params={"before": "nonsense"}), 400)


def test_the_filters_find_rings_motion_and_what_was_saved(owner):
    """On the server, not over the page the app has: a busy doorbell's
    motion alerts can fill a page, and "saved" has to find old clips too."""
    porch = claimed_doorbell(owner)
    motion = alert(porch.hardware, "motion", at=ago(minutes=3))
    ring = alert(porch.hardware, "ring", at=ago(minutes=2))
    saved = alert(porch.hardware, "motion", at=ago(minutes=1))
    expect(api(owner).put(f"/api/devices/{porch.id}/events/{saved}/saved"), 200)

    assert event_ids(activity(owner, porch.id)) == [saved, ring, motion]
    assert event_ids(activity(owner, porch.id, filter="ring")) == [ring]
    assert event_ids(activity(owner, porch.id, filter="motion")) == [saved, motion]
    assert event_ids(activity(owner, porch.id, filter="saved")) == [saved]
    assert event_ids(activity(owner, porch.id, filter="live")) == []


def test_an_unknown_filter_is_400(owner):
    doorbell_id = new_doorbell(owner)

    expect_error(api(owner).get(f"/api/devices/{doorbell_id}/events", params={"filter": "bogus"}), 400)


def test_members_see_the_same_list(owner, member, porch):
    event_id = alert(porch.hardware, "ring")

    find(activity(member, porch.id), event_id)


def test_strangers_get_404(stranger, porch):
    expect_error(api(stranger).get(f"/api/devices/{porch.id}/events"), 404)


def test_without_a_token_it_is_401(porch):
    expect(api().get(f"/api/devices/{porch.id}/events"), 401)
