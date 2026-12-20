"""The live view from the app: the recording turn, watching, and talk.

On a server with live video, POST /live answers with what the browser needs
to join the doorbell's KVS channel (a URL signed for two minutes, TURN
servers, who else is watching, three viewers at most), and talk moves the
microphone between the viewers of a call. Both need AWS's KVS and a doorbell
in a call, and the bench has neither. What is tested here: who may ask, the
answers without live video, and the recording turn, which is the server's
alone.

The recording turn lets one member at a time record the live view, and the
first to press holds it, so the app never offers two people the button at
once. Its holder gives it back when the recording stops. The upload that
follows is in `test_recordings.py`. Not tested: the turn lapses on its own
five and a half minutes after it was taken, or when the holder's socket
drops.
"""

import pytest

from harness import bench
from harness.api import api, expect, expect_error
from harness.app import claimed_doorbell, shared_doorbell, user_id_of
from harness.people import Person

A_SESSION = {"identity": "a-viewer-session"}
"""Which of the caller's screens is talking. Never matched here: without live video nothing gets that far."""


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


def record_on(doorbell_id: str) -> str:
    return f"/api/devices/{doorbell_id}/record"


@pytest.fixture
def turn(porch, owner, member):
    """The porch's recording turn, given back after each test by whoever holds it."""
    yield record_on(porch.id)
    for person in (owner, member):
        api(person).delete(record_on(porch.id))


CALLS = {
    "take-the-turn": ("POST", "record", None),
    "give-it-back": ("DELETE", "record", None),
    "watch": ("POST", "live", None),
    "talk": ("POST", "talk", A_SESSION),
    "stop-talking": ("DELETE", "talk", A_SESSION),
}


def call(person: Person | None, doorbell_id: str, name: str):
    method, what, body = CALLS[name]
    return api(person).request(method, f"/api/devices/{doorbell_id}/{what}", json=body)


@pytest.mark.parametrize("name", CALLS)
def test_it_needs_a_sign_in(porch, name):
    expect(call(None, porch.id, name), 401)


@pytest.mark.parametrize("name", CALLS)
def test_a_stranger_gets_404(porch, stranger, name):
    expect_error(call(stranger, porch.id, name), 404)


@pytest.mark.parametrize("name", ["take-the-turn", "watch", "talk"])
def test_a_removed_member_is_refused_at_once(owner, member, name):
    """Removing someone ends their access straight away: no new way in to
    watch, talk or record. (A viewer URL they already hold lasts two minutes.)"""
    doorbell = claimed_doorbell(owner, member)
    expect(api(owner).delete(f"/api/devices/{doorbell.id}/members/{user_id_of(member)}"), 204)

    expect_error(call(member, doorbell.id, name), 404)


# The recording turn


@pytest.mark.parametrize("who", ["owner", "member"])
def test_any_member_may_take_the_turn(turn, request, who):
    expect(api(request.getfixturevalue(who)).post(turn), 200)


def test_asking_again_while_holding_it_is_200(turn, member):
    """So a retry whose first answer was lost doesn't lock its own sender out."""
    expect(api(member).post(turn), 200)

    expect(api(member).post(turn), 200)


def test_while_someone_records_everyone_else_is_told_who(turn, owner, member):
    """The app shows the refusal as it is, so it must name who is recording."""
    expect(api(member).post(turn), 200)

    error = expect_error(api(owner).post(turn), 409)

    assert member.name in error


def test_only_the_holder_gives_it_back(turn, owner, member):
    expect(api(member).post(turn), 200)

    assert expect(api(owner).delete(turn), 200)["released"] is False
    expect_error(api(owner).post(turn), 409)


def test_once_given_back_the_next_member_may_take_it(turn, owner, member):
    expect(api(member).post(turn), 200)

    assert expect(api(member).delete(turn), 200)["released"] is True
    expect(api(owner).post(turn), 200)


def test_giving_back_a_turn_nobody_holds_is_harmless(turn, member):
    """The app gives the turn back on every way out, whether or not it got it."""
    assert expect(api(member).delete(turn), 200)["released"] is False


def test_the_turn_is_per_doorbell(turn, owner, member):
    expect(api(member).post(turn), 200)
    other = claimed_doorbell(owner)

    expect(api(owner).post(record_on(other.id)), 200)
    api(owner).delete(record_on(other.id))


# Watching and talking


def test_a_doorbell_without_hardware_has_nothing_to_watch(owner, member):
    doorbell_id = shared_doorbell(owner, member)

    expect_error(call(member, doorbell_id, "watch"), 409)


@pytest.mark.skipif(bench.VIDEO, reason="only on a server without live video")
@pytest.mark.parametrize("name", ["watch", "talk", "stop-talking"])
def test_without_live_video_the_answer_is_503(porch, member, name):
    """The app shows the error rather than a black rectangle."""
    expect_error(call(member, porch.id, name), 503)
