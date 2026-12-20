"""The doorbell's own link to the server, through AWS IoT Core.

A doorbell holds a connection to IoT Core, not to the server. What it says,
and its connects and disconnects, come to the server through IoT Core's
rules and a queue (the inbox); what the server says to it goes out through
IoT Core's publish API. On the bench both are stand-ins, and the tests play
the doorbell (harness/doorbell_link.py). So this pins the envelope IoT
Core's rules write, which the new server's worker will read from the same
queue.

Here: coming online and going offline, the hello, alerts sent the real way
and acknowledged, the visitor's name, the Wi-Fi signal, a message from the
wrong client, and a deleted doorbell being told. Updates and Wi-Fi changes
are in `test_doorbell_commands.py`, and the faces list in
`test_faces_on_the_doorbell.py`.
"""

import time

import httpx
import pytest

from harness.api import api, expect
from harness.app import activity, claimed_doorbell, event_ids
from harness.clips import ago, alert, iso, new_event_id
from harness.doorbell_link import bring_online, the_doorbell
from harness.event_json import check_shape
from harness.waiting import eventually


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def member(people):
    return people.sign_up()


@pytest.fixture
def porch(owner, member):
    """A doorbell of its own for each test: what it last said is part of its state."""
    return claimed_doorbell(owner, member)


def now_ms() -> int:
    return int(time.time() * 1000)


def online_status(person, doorbell_id: str) -> str:
    return the_doorbell(person, doorbell_id)["status"]


# Online and offline


def test_connecting_puts_it_online(link, sockets, owner, porch):
    screen, before = sockets.browser(owner, porch.id)
    assert before["connected"] is False

    link.doorbell(porch.hardware).connect()

    assert screen.next("presence")["connected"] is True
    shown = eventually(lambda: the_doorbell(owner, porch.id), lambda d: d["status"] == "online")
    assert shown["lastContactAt"] is not None
    _, later = sockets.browser(owner, porch.id)
    assert later["connected"] is True


def test_disconnecting_takes_it_offline_and_its_signal_with_it(link, sockets, owner, porch):
    """The disconnect counts once it has settled for five seconds, as AWS advises."""
    bell = bring_online(link, porch, owner)
    screen, _ = sockets.browser(owner, porch.id)
    bell.say("link", rssi=-61, ssid="Home")
    screen.next("link")

    bell.disconnect()

    assert screen.next("presence", within=15.0)["connected"] is False
    shown = the_doorbell(owner, porch.id)
    assert (shown["status"], shown["lastContactAt"] is not None) == ("offline", True)
    _, later = sockets.browser(owner, porch.id)
    assert (later["connected"], later["rssi"], later["ssid"]) == (False, None, None)


def test_back_within_seconds_is_never_shown_offline(link, sockets, owner, porch):
    """A blip: the disconnect is followed at once by a new connection."""
    bell = bring_online(link, porch, owner)
    screen, _ = sockets.browser(owner, porch.id)

    bell.disconnect()
    bell.connect()

    assert [f for f in screen.frames(within=8.0) if f["type"] == "presence" and not f["connected"]] == []
    assert online_status(owner, porch.id) == "online"


def test_an_old_connections_late_disconnect_changes_nothing(link, sockets, owner, porch):
    """A doorbell that reconnects has its old connection thrown out, and that
    one's disconnect can arrive after the new connect. Its lower version says it is old."""
    bell = bring_online(link, porch, owner)
    old = bell.connection
    bell.connect()
    screen, _ = sockets.browser(owner, porch.id)

    bell.disconnect(connection=old, at=now_ms() - 6000)

    assert [f for f in screen.frames(within=4.0) if f["type"] == "presence"] == []
    assert online_status(owner, porch.id) == "online"


# The hello


def test_the_hello_says_what_it_runs(link, sockets, owner, porch):
    screen, _ = sockets.browser(owner, porch.id)
    bell = link.doorbell(porch.hardware)
    bell.connect()

    bell.hello(version="ct-2.0", updater=True, wifi=True, setupSsid="Porchlight-AB12")

    assert screen.next("software")["firmware"]["version"] == "ct-2.0"
    shown = eventually(lambda: the_doorbell(owner, porch.id), lambda d: d["firmware"] is not None)
    firmware = shown["firmware"]
    assert (firmware["version"], firmware["updater"], firmware["wifi"]) == ("ct-2.0", True, True)
    assert shown["setupSsid"] == "Porchlight-AB12"


def test_an_older_hello_arriving_late_changes_nothing(link, owner, porch):
    """The queue keeps no order. When IoT Core took it is what counts."""
    bell = bring_online(link, porch, owner, version="ct-3.0")

    bell.hello(version="ct-2.0", received_at=now_ms() - 60_000)

    time.sleep(3)
    assert the_doorbell(owner, porch.id)["firmware"]["version"] == "ct-3.0"


# Alerts


def say_alert(bell, kind: str = "motion", event_id: str | None = None, **extra) -> str:
    """What the daemon hands the bridge: an id of its own, the kind, and when."""
    event_id = event_id or new_event_id()
    bell.say("event", eventId=event_id, kind=kind, at=iso(ago(seconds=3)), **extra)
    return event_id


def test_an_alert_is_filed_told_and_acknowledged(link, sockets, owner, member, porch):
    bell = bring_online(link, porch, owner)
    screen, _ = sockets.browser(member, porch.id)

    event_id = say_alert(bell, "motion")

    assert bell.sent("event-ack") == {"type": "event-ack", "eventId": event_id, "kind": "motion", "ok": True}
    event = screen.next("event")["event"]
    check_shape(event)
    assert (event["eventId"], event["type"]) == (event_id, "motion")
    assert event_id in event_ids(activity(member, porch.id))


def test_an_alert_sent_again_is_filed_once_and_acknowledged_again(link, owner, porch):
    """The doorbell sends an alert until it hears the ack, so the same one can arrive twice."""
    bell = bring_online(link, porch, owner)
    event_id = say_alert(bell)
    bell.sent("event-ack")

    say_alert(bell, event_id=event_id)

    assert bell.sent("event-ack")["ok"] is True
    assert event_ids(activity(owner, porch.id)).count(event_id) == 1


def test_each_kind_sent_is_acknowledged_as_sent(link, owner, porch):
    """Motion, then a ring at the same visit: one row, now a ring, but each
    message acknowledged by the kind it carried, which is how the doorbell
    knows which of its messages arrived."""
    bell = bring_online(link, porch, owner)
    event_id = say_alert(bell, "motion")
    first = bell.sent("event-ack")

    say_alert(bell, "ring", event_id=event_id)
    second = bell.sent("event-ack")

    assert (first["kind"], second["kind"]) == ("motion", "ring")
    rows = [e for e in activity(owner, porch.id)["events"] if e["eventId"] == event_id]
    assert [row["type"] for row in rows] == ["ring"]


@pytest.mark.parametrize(
    "wrong", [{"kind": "knock"}, {"at": "not a time"}], ids=["an-unknown-kind", "an-unreadable-time"]
)
def test_an_alert_that_will_never_be_right_is_refused_for_good(link, owner, porch, wrong):
    """`ok: false` tells the doorbell to stop sending it."""
    bell = bring_online(link, porch, owner)
    event_id = new_event_id()
    bell.say("event", **({"eventId": event_id, "kind": "ring", "at": iso(ago(seconds=3))} | wrong))

    ack = bell.sent("event-ack")

    assert (ack["eventId"], ack["ok"]) == (event_id, False)
    assert ack["error"]
    assert event_id not in event_ids(activity(owner, porch.id))


def test_a_recognised_visitor_is_named(link, sockets, owner, member, porch):
    bell = bring_online(link, porch, owner)
    faces = f"/api/devices/{porch.id}/faces"
    person_id = expect(api(owner).post(faces, json={"name": "Ada"}), 201)["person"]["id"]
    screen, _ = sockets.browser(member, porch.id)

    event_id = say_alert(bell, "ring", meta={"faces": [{"person": person_id, "score": 0.71}]})
    bell.sent("event-ack")

    assert screen.next("event")["event"]["visitor"] == "Ada"
    row = next(e for e in activity(member, porch.id)["events"] if e["eventId"] == event_id)
    assert row["visitor"] == "Ada"


def test_a_face_nobody_knows_names_nobody(link, owner, porch):
    bell = bring_online(link, porch, owner)

    event_id = say_alert(bell, "ring", meta={"faces": [{"person": None, "score": 0.4}]})
    bell.sent("event-ack")

    row = next(e for e in activity(owner, porch.id)["events"] if e["eventId"] == event_id)
    assert row.get("visitor") is None


# The Wi-Fi signal


def test_the_wifi_signal_is_passed_on(link, sockets, owner, porch):
    bell = bring_online(link, porch, owner)
    screen, _ = sockets.browser(owner, porch.id)

    bell.say("link", rssi=-61.4, ssid="Home")

    shown = screen.next("link")
    assert (shown["rssi"], shown["ssid"]) == (-61, "Home")
    _, later = sockets.browser(owner, porch.id)
    assert (later["rssi"], later["ssid"]) == (-61, "Home")


def test_a_stale_signal_reading_is_not_passed_on(link, sockets, owner, porch):
    """A reading means nothing once old; one that waited in the queue is dropped."""
    bell = bring_online(link, porch, owner)
    screen, _ = sockets.browser(owner, porch.id)

    bell.say("link", rssi=-61, ssid="Home", received_at=now_ms() - 120_000)

    assert [f for f in screen.frames(within=3.0) if f["type"] == "link"] == []


# Who may speak for a doorbell


def test_a_message_published_by_another_client_is_ignored(link, owner, porch):
    """IoT Core's policy lets a doorbell publish only under its own name; the
    server checks the client anyway, as the line between "a doorbell said"
    and "something said it was a doorbell"."""
    bell = bring_online(link, porch, owner)
    event_id = new_event_id()

    bell.say("event", eventId=event_id, kind="ring", at=iso(ago(seconds=3)), published_by="someone-else")

    assert bell.all_sent("event-ack", within=3.0) == []
    assert event_id not in event_ids(activity(owner, porch.id))


# Deleted


def test_a_deleted_doorbell_is_told_and_what_it_recorded_is_deleted(link, owner, porch):
    """`removed` turns into the doorbell's fault pattern. Its clips and the
    photos of the people it knew go from the bucket too: the links the app
    and the doorbell were given stop working."""
    bell = bring_online(link, porch, owner, faces={"model": "bench-model", "revision": None})
    bell.sent("faces-sync")
    event_id = alert(porch.hardware, "ring")
    clip_url = expect(api(owner).get(f"/api/devices/{porch.id}/events/{event_id}/clip"), 200)["url"]
    faces = f"/api/devices/{porch.id}/faces"
    person_id = expect(api(owner).post(faces, json={"name": "Ada"}), 201)["person"]["id"]
    photo = b"\xff\xd8\xff\xe0" + b"\x00" * 2044
    expect(
        api(owner).post(f"{faces}/{person_id}/photos", content=photo, headers={"Content-Type": "image/jpeg"}),
        201,
    )
    photo_url = bell.sent("faces-sync")["people"][0]["photos"][0]["url"]
    assert httpx.get(clip_url).status_code == httpx.get(photo_url).status_code == 200

    expect(api(owner).delete(f"/api/devices/{porch.id}"), 204)

    assert bell.sent("removed")["reason"]
    assert httpx.get(clip_url).status_code == httpx.get(photo_url).status_code == 404
