"""A doorbell uploading a clip, in the three steps upload-clip.py takes:

1. POST /api/clips/{eventId}/upload-url with the size, for a signed URL
2. a plain PUT of the bytes to that URL, straight to the bucket
3. POST /api/clips/{eventId}/confirm with what the clip is

The doorbell judges the whole thing by the last answer: only a 204 there
lets it delete its own copy. What the confirm does to Activity is in
test_activity.py.
"""

from datetime import timedelta
from email.utils import parsedate_to_datetime

import pytest

from harness.api import api, expect, expect_error
from harness.clips import ask_for_a_grant, confirm, fake_clip, new_event_id, put, report, upload
from harness.event_json import when

MAX_CLIP_BYTES = 100 * 1024 * 1024


def test_a_clip_goes_up_in_three_steps(doorbell):
    event_id = new_event_id()
    clip = fake_clip(4096)

    grant = expect(ask_for_a_grant(doorbell, event_id, {"bytes": len(clip)}), 201)

    assert grant["method"] == "PUT"
    assert grant["url"].startswith("http")
    assert grant["headers"]["Content-Type"] == "video/mp4"
    assert grant["status"] == "pending"
    assert 200 <= put(grant, clip) < 300
    expect(confirm(doorbell, event_id, report(size=len(clip))), 204)


def test_a_grant_is_good_for_fifteen_minutes(doorbell):
    """Long enough for 100 MiB on a slow uplink. Measured against the
    server's own Date header, so a clock difference between the test machine
    and the server doesn't matter."""
    answer = ask_for_a_grant(doorbell, new_event_id(), {"bytes": 1024})

    expires_at = when(expect(answer, 201)["expiresAt"])
    server_now = parsedate_to_datetime(answer.headers["Date"])
    assert timedelta(minutes=15, seconds=-5) <= expires_at - server_now <= timedelta(minutes=15, seconds=5)


def test_confirming_again_is_fine_and_a_new_grant_says_stored(doorbell):
    """A doorbell that crashed after confirming confirms again, and must not be told it failed."""
    event_id = new_event_id()
    clip = fake_clip(2048)
    upload(doorbell, event_id, clip)

    expect(confirm(doorbell, event_id, report(size=len(clip))), 204)
    expect(confirm(doorbell, event_id, report(size=len(clip))), 204)

    assert expect(ask_for_a_grant(doorbell, event_id, {"bytes": len(clip)}), 201)["status"] == "stored"


def test_a_confirm_with_nothing_uploaded_is_409(doorbell):
    event_id = new_event_id()
    expect(ask_for_a_grant(doorbell, event_id, {"bytes": 1024}), 201)

    expect_error(confirm(doorbell, event_id, report(size=1024)), 409)


def test_a_confirm_that_disagrees_on_the_size_is_409(doorbell):
    """A truncated upload can still get a 2xx from the bucket; the sizes are what catch it."""
    event_id = new_event_id()
    clip = fake_clip(4096)
    upload(doorbell, event_id, clip)

    expect(confirm(doorbell, event_id, report(size=len(clip) - 1)), 409)


@pytest.mark.parametrize(
    "kind",
    [None, "live", "knock"],
    ids=["no kind", "a recording", "an unknown kind"],
)
def test_a_confirm_must_say_motion_or_ring(doorbell, kind):
    """A 400 is permanent: the doorbell stops sending that one. A recording
    is made by a member from the live view, never filed by a doorbell."""
    event_id = new_event_id()
    upload(doorbell, event_id, fake_clip())

    expect_error(confirm(doorbell, event_id, report(kind)), 400)


def test_a_confirm_with_a_time_that_is_not_one_is_400(doorbell):
    event_id = new_event_id()
    upload(doorbell, event_id, fake_clip())

    expect_error(confirm(doorbell, event_id, {**report(), "at": "yesterday-ish"}), 400)


@pytest.mark.parametrize("size", [0, -1, 1.5, "12"])
def test_the_size_must_be_a_positive_whole_number(doorbell, size):
    expect_error(ask_for_a_grant(doorbell, new_event_id(), {"bytes": size}), 400)


def test_a_clip_over_100_mib_is_refused(doorbell):
    expect(ask_for_a_grant(doorbell, new_event_id(), {"bytes": MAX_CLIP_BYTES + 1}), 400)


def test_a_grant_without_a_size_is_still_given(doorbell):
    """Doorbells on releases from before the size was sent still get a grant."""
    grant = expect(ask_for_a_grant(doorbell, new_event_id(), None), 201)

    assert grant["method"] == "PUT"


def test_without_a_credential_it_is_401():
    expect(api().post(f"/api/clips/{new_event_id()}/upload-url", json={"bytes": 1024}), 401)
