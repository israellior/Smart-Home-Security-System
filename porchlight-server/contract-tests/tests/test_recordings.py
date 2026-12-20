"""Recordings from the live view, made by a member's browser rather than the doorbell.

The same three steps as a doorbell's clip, asked for by the member:

1. POST /api/devices/{id}/recordings with the size and length, for an
   eventId of the server's own and a grant for exactly that size
2. a PUT of the bytes to the bucket
3. POST /api/devices/{id}/recordings/{eventId}/confirm

Only then does it appear in Activity, as a "live" row that says who
recorded it. It is news to nobody: no badge, no notification. Taking the
turn to record (POST /record) belongs to the live view and is tested there.
"""

from datetime import timedelta
from email.utils import parsedate_to_datetime

import httpx
import pytest

from harness import event_json
from harness.api import api, expect, expect_error
from harness.app import (
    activity,
    claimed_doorbell,
    event_ids,
    join,
    new_doorbell,
    new_event_count,
    new_share_code,
    user_id_of,
)
from harness.clips import fake_clip, put
from harness.event_json import when

MAX_BYTES = 100 * 1024 * 1024
LONGEST_MS = 5 * 60 * 1000 + 5000
"""Five minutes, where the browser stops on its own, and five seconds for its clock."""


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
    """No alerts are sent to this one, so every badge on it stays at zero."""
    return claimed_doorbell(owner, member)


def recordings_of(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}/recordings"


def confirm_path(doorbell_id: str, event_id: str) -> str:
    return f"/api/devices/{doorbell_id}/recordings/{event_id}/confirm"


def start(person, doorbell_id: str, clip: bytes, duration_ms: int = 12000) -> httpx.Response:
    return api(person).post(recordings_of(doorbell_id), json={"bytes": len(clip), "durationMs": duration_ms})


def record(person, doorbell_id: str, clip: bytes, duration_ms: int = 12000) -> dict:
    """All three steps. Returns the confirmed event."""
    grant = expect(start(person, doorbell_id, clip, duration_ms), 201)
    assert 200 <= put(grant, clip) < 300
    return expect(api(person).post(confirm_path(doorbell_id, grant["eventId"])), 200)["event"]


def test_a_recording_goes_into_activity_in_three_steps(owner, member, porch):
    clip = fake_clip(2048)

    grant = expect(start(member, porch.id, clip), 201)
    assert grant["eventId"]
    assert grant["method"] == "PUT"
    assert grant["url"].startswith("http")
    assert grant["headers"]["Content-Type"] == "video/mp4"
    assert 200 <= put(grant, clip) < 300
    event = expect(api(member).post(confirm_path(porch.id, grant["eventId"])), 200)["event"]

    event_json.check_shape(event)
    assert event["eventId"] == grant["eventId"]
    assert event["type"] == "live"
    assert event["meta"]["recordedBy"] == {"id": user_id_of(member), "name": member.name}
    assert event["clip"] == {"durationMs": 12000, "partial": False, "bytes": len(clip)}
    assert grant["eventId"] in event_ids(activity(owner, porch.id, filter="live"))
    playback = expect(api(owner).get(f"/api/devices/{porch.id}/events/{grant['eventId']}/clip"), 200)
    assert httpx.get(playback["url"], timeout=30.0).content == clip


def test_a_recording_is_dated_from_when_it_started(member, porch):
    """The moment of the grant, less the recording's length, by the server's clock, not the phone's."""
    clip = fake_clip(1024)
    answer = start(member, porch.id, clip, duration_ms=20000)
    grant = expect(answer, 201)
    assert 200 <= put(grant, clip) < 300

    event = expect(api(member).post(confirm_path(porch.id, grant["eventId"])), 200)["event"]

    started = parsedate_to_datetime(answer.headers["Date"]) - timedelta(milliseconds=20000)
    assert abs(when(event["at"]) - started) < timedelta(seconds=3)


def test_a_recording_is_news_to_nobody(owner, member, porch):
    record(member, porch.id, fake_clip())

    assert new_event_count(owner, porch.id) == 0
    assert new_event_count(member, porch.id) == 0


def test_confirming_again_is_fine(member, porch):
    """The member's confirm can fail on the way back, and the retry must find the same recording."""
    clip = fake_clip()
    grant = expect(start(member, porch.id, clip), 201)
    assert 200 <= put(grant, clip) < 300
    first = expect(api(member).post(confirm_path(porch.id, grant["eventId"])), 200)["event"]

    again = expect(api(member).post(confirm_path(porch.id, grant["eventId"])), 200)["event"]

    assert again["_id"] == first["_id"]


def test_only_the_member_who_started_it_can_confirm_it(owner, member, porch):
    clip = fake_clip()
    grant = expect(start(member, porch.id, clip), 201)
    assert 200 <= put(grant, clip) < 300

    expect_error(api(owner).post(confirm_path(porch.id, grant["eventId"])), 404)


def test_a_confirm_before_the_upload_is_409(member, porch):
    grant = expect(start(member, porch.id, fake_clip()), 201)

    expect_error(api(member).post(confirm_path(porch.id, grant["eventId"])), 409)


def test_an_upload_of_the_wrong_size_is_409(member, porch):
    grant = expect(start(member, porch.id, fake_clip(2048)), 201)
    assert 200 <= put(grant, fake_clip(1000)) < 300

    expect_error(api(member).post(confirm_path(porch.id, grant["eventId"])), 409)


def test_a_recording_never_started_is_404(member, porch):
    expect_error(api(member).post(confirm_path(porch.id, "no-such-recording")), 404)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"bytes": 0, "durationMs": 1000},
        {"bytes": -5, "durationMs": 1000},
        {"bytes": 1.5, "durationMs": 1000},
        {"bytes": "10", "durationMs": 1000},
        {"bytes": 10},
        {"bytes": 10, "durationMs": 0},
        {"bytes": 10, "durationMs": "1000"},
        {"bytes": 10, "durationMs": LONGEST_MS + 1},
    ],
    ids=[
        "nothing",
        "no bytes",
        "negative bytes",
        "fractional bytes",
        "bytes as text",
        "no length",
        "zero length",
        "length as text",
        "too long",
    ],
)
def test_a_size_and_length_that_are_not_one_are_400(member, porch, body):
    expect_error(api(member).post(recordings_of(porch.id), json=body), 400)


def test_five_minutes_and_five_seconds_is_the_longest(member, porch):
    expect(api(member).post(recordings_of(porch.id), json={"bytes": 10, "durationMs": LONGEST_MS}), 201)


def test_over_100_mib_is_413(member, porch):
    expect_error(
        api(member).post(recordings_of(porch.id), json={"bytes": MAX_BYTES + 1, "durationMs": 1000}), 413
    )


def test_a_doorbell_without_hardware_has_nothing_to_record(owner):
    doorbell_id = new_doorbell(owner)

    expect_error(api(owner).post(recordings_of(doorbell_id), json={"bytes": 10, "durationMs": 1000}), 409)


def test_thirty_recordings_an_hour_and_the_next_is_429(people, owner, porch):
    """Per member, across doorbells: far beyond anyone pressing Record by
    hand, a ceiling on a script. In Node the count lives in the process's
    memory, like the claim limits."""
    prolific = people.sign_up()
    expect(join(prolific, new_share_code(owner, porch.id)), 201)
    for _ in range(30):
        expect(api(prolific).post(recordings_of(porch.id), json={"bytes": 10, "durationMs": 1000}), 201)

    limited = api(prolific).post(recordings_of(porch.id), json={"bytes": 10, "durationMs": 1000})

    expect_error(limited, 429)
    assert int(limited.headers["Retry-After"]) > 0


def test_strangers_get_404(stranger, porch):
    expect_error(api(stranger).post(recordings_of(porch.id), json={"bytes": 10, "durationMs": 1000}), 404)
