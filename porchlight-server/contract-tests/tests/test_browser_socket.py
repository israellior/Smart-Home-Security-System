"""/signal: the app's live line to the server.

A browser with a doorbell open says `hello` with the person's sign-in and the
doorbell's id. It is let in with where things stand (`hello-ok`), and then
told as things happen there: alerts and their clips, saves, who is
recording, a change to the people the doorbell knows. A refusal is a
`hello-error` and close code 4002, which the app does not reconnect on; so
is being cut off for good, by removal, "sign out everywhere" or deleting the
account.

Browsers only. Doorbells talk through AWS IoT Core, which the bench doesn't
have. So these are not tested here: presence, the Wi-Fi signal and networks,
software updates, and, needing KVS, who is watching or talking and whether
the call is up. The app also sends `watching` and `leave` for a KVS view;
only the answer to a session the server doesn't know is tested.
"""

import secrets

import pytest

from harness.api import api, expect
from harness.app import claimed_doorbell, new_doorbell, user_id_of
from harness.browser_socket import NO_HELLO, TOO_BIG, UNAUTHORIZED
from harness.clips import alert
from harness.event_json import CLIP_READS, check_shape
from harness.people import Person

NOT_A_DOORBELL = "6b1faeabce44df67cf50fbf6"
"""Shaped like a doorbell's id, but nobody's."""

MAX_FRAME = 64 * 1024
"""The largest frame the server reads. The app's largest, a hello, is about a kilobyte."""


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


def as_recorder(person: Person) -> dict:
    return {"userId": user_id_of(person), "name": person.name}


# Getting in


@pytest.mark.parametrize("who", ["owner", "member"])
def test_a_member_is_let_in_with_where_things_stand(sockets, porch, request, who):
    """What the app shows at once rather than waiting for the next change.
    Nothing is going on at a doorbell that has never connected."""
    _, ok = sockets.browser(request.getfixturevalue(who), porch.id)

    shown = {
        name: ok[name] for name in ("connected", "recorder", "talker", "viewers", "callLive", "rssi", "ssid")
    }
    assert shown == {
        "connected": False,
        "recorder": None,
        "talker": None,
        "viewers": [],
        "callLive": False,
        "rssi": None,
        "ssid": None,
    }


@pytest.mark.parametrize(
    "who",
    [
        "no-token",
        "not-a-token",
        "a-stranger",
        "no-such-doorbell",
        "not-a-doorbell-id",
        "no-role",
        "another-role",
    ],
)
def test_anyone_else_is_refused_for_good(sockets, porch, owner, stranger, who):
    token, doorbell_id, role = {
        "no-token": (None, porch.id, "browser"),
        "not-a-token": ("not-a-token", porch.id, "browser"),
        "a-stranger": (stranger.access_token, porch.id, "browser"),
        "no-such-doorbell": (owner.access_token, NOT_A_DOORBELL, "browser"),
        "not-a-doorbell-id": (owner.access_token, "not-an-id", "browser"),
        "no-role": (owner.access_token, porch.id, None),
        "another-role": (owner.access_token, porch.id, "admin"),
    }[who]
    socket = sockets.hello(token, doorbell_id, role)

    assert socket.next("hello-error")["error"]
    assert socket.closed() == UNAUTHORIZED


def test_a_socket_that_says_nothing_is_closed(sockets):
    """Ten seconds without a hello: a socket that says nothing is broken or probing."""
    assert sockets.open().closed(within=15.0) == NO_HELLO


def test_a_frame_over_64_kib_closes_the_socket(sockets, porch, member):
    socket, _ = sockets.browser(member, porch.id)

    socket.send_text("x" * (MAX_FRAME + 1))

    assert socket.closed() == TOO_BIG


# Told as things happen


def test_an_alert_and_its_clip_reach_every_member(sockets, porch, owner, member):
    screens = [sockets.browser(person, porch.id)[0] for person in (owner, member)]

    event_id = alert(porch.hardware, "motion")

    for screen in screens:
        event = screen.next("event")["event"]
        check_shape(event)
        assert (event["eventId"], event["type"]) == (event_id, "motion")
        clip = screen.next("clip")
        assert clip["eventId"] == event_id
        assert all(name in clip["clip"] for name in CLIP_READS)


def test_motion_turning_into_ring_is_told_again(sockets, porch, member):
    screen, _ = sockets.browser(member, porch.id)
    event_id = alert(porch.hardware, "motion")
    screen.next("event")

    alert(porch.hardware, "ring", event_id=event_id)

    event = screen.next("event")["event"]
    assert (event["eventId"], event["type"]) == (event_id, "ring")


def test_nothing_from_another_doorbell(sockets, porch, owner):
    elsewhere, _ = sockets.browser(owner, new_doorbell(owner))

    alert(porch.hardware, "motion")

    assert elsewhere.frames(within=2.0) == []


def test_saving_and_unsaving_are_told(sockets, porch, owner, member):
    screen, _ = sockets.browser(owner, porch.id)
    event_id = alert(porch.hardware, "motion")
    saved_on = f"/api/devices/{porch.id}/events/{event_id}/saved"

    expect(api(member).put(saved_on), 200)
    saved = screen.next("event-saved")["event"]
    expect(api(member).delete(saved_on), 200)
    unsaved = screen.next("event-saved")["event"]

    assert (saved["eventId"], saved["savedBy"]["name"]) == (event_id, member.name)
    assert saved["savedAt"] is not None
    assert (unsaved["eventId"], unsaved["savedAt"]) == (event_id, None)


def test_who_is_recording_is_told_to_everyone(sockets, porch, turn, owner, member):
    screens = [sockets.browser(person, porch.id)[0] for person in (owner, member)]

    expect(api(member).post(turn), 200)
    taken = [screen.next("record-floor")["recorder"] for screen in screens]
    expect(api(member).delete(turn), 200)
    freed = [screen.next("record-floor")["recorder"] for screen in screens]

    assert taken == [as_recorder(member)] * 2
    assert freed == [None, None]


def test_arriving_mid_recording_shows_who_has_it(sockets, porch, turn, owner, member):
    """So the button is shown taken, rather than found taken by pressing it."""
    expect(api(member).post(turn), 200)

    _, ok = sockets.browser(owner, porch.id)

    assert ok["recorder"] == as_recorder(member)


def test_closing_the_tab_gives_the_turn_back(sockets, porch, turn, owner, member):
    """A closed tab has stopped recording, whether it said so or not."""
    watching, _ = sockets.browser(owner, porch.id)
    recording, _ = sockets.browser(member, porch.id)
    expect(api(member).post(turn), 200)
    watching.next("record-floor")

    recording.close()

    assert watching.next("record-floor")["recorder"] is None
    expect(api(owner).post(turn), 200)


def test_a_change_to_who_the_doorbell_knows_is_told(sockets, porch, owner, member):
    """So someone else's open People list reloads. Told for a photo added and
    for a person removed: the changes the doorbell itself is sent."""
    screen, _ = sockets.browser(member, porch.id)
    faces = f"/api/devices/{porch.id}/faces"
    person_id = expect(api(owner).post(faces, json={"name": "Ada"}), 201)["person"]["id"]

    photo = b"\xff\xd8\xff\xe0" + secrets.token_bytes(2044)
    expect(
        api(owner).post(f"{faces}/{person_id}/photos", content=photo, headers={"Content-Type": "image/jpeg"}),
        201,
    )
    after_photo = screen.next("faces-changed")["revision"]
    expect(api(owner).delete(f"{faces}/{person_id}"), 204)
    after_removal = screen.next("faces-changed")["revision"]

    assert after_removal > after_photo


def test_watching_a_view_the_server_does_not_know_is_ended(sockets, porch, member):
    """A KVS viewer whose session is gone (the server restarted, say) is told
    to stop, rather than waiting on a picture that won't come."""
    screen, _ = sockets.browser(member, porch.id)
    client_id = "viewer-" + secrets.token_hex(9)

    screen.send({"type": "watching", "clientId": client_id, "connected": True})

    assert screen.next("watch-ended")["clientId"] == client_id


# Cut off


def test_being_removed_closes_the_socket_for_good(sockets, owner, member):
    doorbell = claimed_doorbell(owner, member)
    staying, _ = sockets.browser(owner, doorbell.id)
    removed, _ = sockets.browser(member, doorbell.id)

    expect(api(owner).delete(f"/api/devices/{doorbell.id}/members/{user_id_of(member)}"), 204)

    assert removed.closed() == UNAUTHORIZED
    assert staying.frames(within=1.0) == []


def test_signing_out_everywhere_closes_the_socket_for_good(sockets, people):
    leaving = people.sign_up()
    socket, _ = sockets.browser(leaving, new_doorbell(leaving))

    expect(api(leaving).post("/api/auth/sign-out-everywhere"), 204)

    assert socket.closed() == UNAUTHORIZED


def test_a_token_from_before_signing_out_everywhere_is_refused(sockets, people):
    leaving = people.sign_up()
    doorbell_id = new_doorbell(leaving)
    expect(api(leaving).post("/api/auth/sign-out-everywhere"), 204)

    socket = sockets.hello(leaving.access_token, doorbell_id)

    assert socket.next("hello-error")["error"]
    assert socket.closed() == UNAUTHORIZED


def test_deleting_the_account_closes_the_socket_for_good(sockets, people):
    leaving = people.sign_up()
    socket, _ = sockets.browser(leaving, new_doorbell(leaving))

    expect(api(leaving).delete("/api/auth/me"), 204)

    assert socket.closed() == UNAUTHORIZED
