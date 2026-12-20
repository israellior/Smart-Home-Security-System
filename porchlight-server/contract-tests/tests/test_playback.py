"""GET /api/devices/{id}/events/{eventId}/clip: playing a clip.

A short-lived signed URL, asked for when someone presses play, so the
browser fetches from the bucket and the server stays out of the way. Not in
the list itself: a URL from a list loaded ten minutes ago would have expired.
"""

from datetime import timedelta
from email.utils import parsedate_to_datetime

import httpx
import pytest

from harness.api import api, expect, expect_error
from harness.app import claimed_doorbell
from harness.clips import alert, ask_for_a_grant, fake_clip, new_event_id, put
from harness.event_json import when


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


def clip_of(doorbell_id: str, event_id: str) -> str:
    return f"/api/devices/{doorbell_id}/events/{event_id}/clip"


def test_a_clip_plays_from_a_url_good_for_fifteen_minutes(member, porch):
    clip = fake_clip(2048)
    event_id = alert(porch.hardware, "ring", clip=clip)

    answer = api(member).get(clip_of(porch.id, event_id))

    playback = expect(answer, 200)
    assert playback["durationMs"] == 15000
    assert playback["partial"] is False
    assert playback["bytes"] == len(clip)
    server_now = parsedate_to_datetime(answer.headers["Date"])
    lifetime = when(playback["expiresAt"]) - server_now
    assert timedelta(minutes=15, seconds=-5) <= lifetime <= timedelta(minutes=15, seconds=5)
    fetched = httpx.get(playback["url"], timeout=30.0)
    assert fetched.status_code == 200
    assert fetched.content == clip


def test_a_clip_that_was_never_confirmed_does_not_play(owner, porch):
    """Uploaded but not confirmed is a clip the server doesn't know is whole."""
    event_id = new_event_id()
    grant = expect(ask_for_a_grant(porch.hardware, event_id, {"bytes": 1024}), 201)
    assert 200 <= put(grant, fake_clip(1024)) < 300

    expect_error(api(owner).get(clip_of(porch.id, event_id)), 404)


def test_an_event_without_a_clip_is_404(owner, porch):
    expect_error(api(owner).get(clip_of(porch.id, "no-such-event")), 404)


def test_strangers_get_404(stranger, porch):
    event_id = alert(porch.hardware)

    expect_error(api(stranger).get(clip_of(porch.id, event_id)), 404)
