"""Update now and Wi-Fi with the doorbell online, through its link.

The owner asks in the app; the server asks the doorbell (published through
IoT Core), answers 202 at once, and passes on what the doorbell reports to
the app's socket as it comes. Who may ask, and the answers for a doorbell
that is offline, are in `test_doorbell_control.py`.

Updates: the doorbell downloads the bundle from the URL it is sent, installs
it, restarts, and its first hello after says which version it came back on.
That one hello is how a rollback is noticed: nothing on the doorbell reports
it in so many words.
"""

import httpx
import pytest

from harness.api import api, expect, expect_error
from harness.app import claimed_doorbell
from harness.doorbell_link import bring_online, the_doorbell
from harness.releases import bundle, publish, uploaded
from harness.waiting import eventually

RUNNING = "ct-1.0"
"""What the doorbells here run before an update."""


@pytest.fixture(scope="module")
def owner(people):
    return people.sign_up()


@pytest.fixture
def porch(owner):
    return claimed_doorbell(owner)


@pytest.fixture
def release(build_machine) -> dict:
    """A release published for this test, so it is the latest: its version,
    size and SHA-256, and the bundle."""
    data = bundle()
    about = uploaded(build_machine, data)
    expect(publish(build_machine, about["version"]), 200)
    return about | {"bundle": data}


def update_now(owner, doorbell_id: str) -> httpx.Response:
    return api(owner).post(f"/api/devices/{doorbell_id}/update")


def started_update(link, owner, porch, release):
    bell = bring_online(link, porch, owner, version=RUNNING)
    expect(update_now(owner, porch.id), 202)
    bell.sent("update")
    return bell


def update_of(owner, doorbell_id: str, state: str) -> dict:
    """The doorbell's update as the app sees it, once it has reached this state."""
    shown = eventually(
        lambda: the_doorbell(owner, doorbell_id), lambda d: (d["update"] or {}).get("state") == state
    )
    return shown


# Update now


def test_update_now_sends_the_doorbell_the_latest_release(link, sockets, owner, porch, release):
    bell = bring_online(link, porch, owner, version=RUNNING)
    screen, _ = sockets.browser(owner, porch.id)

    started = expect(update_now(owner, porch.id), 202)["update"]

    assert (started["state"], started["version"]) == ("sent", release["version"])
    sent = bell.sent("update")
    assert (sent["version"], sent["bytes"], sent["sha256"]) == (
        release["version"],
        release["bytes"],
        release["sha256"],
    )
    assert httpx.get(sent["url"]).content == release["bundle"]
    assert screen.next("software")["update"]["state"] == "sent"


def test_update_now_while_one_is_under_way_is_409(link, owner, porch, release):
    started_update(link, owner, porch, release)

    expect_error(update_now(owner, porch.id), 409)


def test_update_now_for_a_doorbell_already_on_it_is_409(link, owner, porch, release):
    bring_online(link, porch, owner, version=release["version"])

    expect_error(update_now(owner, porch.id), 409)


def test_update_now_for_a_doorbell_that_cannot_update_itself_is_409(link, owner, porch, release):
    """One that needs one update by hand before it can take them itself."""
    bring_online(link, porch, owner, version=RUNNING, updater=False)

    expect_error(update_now(owner, porch.id), 409)


def test_progress_is_shown(link, sockets, owner, porch, release):
    bell = started_update(link, owner, porch, release)
    screen, _ = sockets.browser(owner, porch.id)

    bell.say("update-status", version=release["version"], state="downloading", progress=0.5)

    assert screen.next("software")["update"]["progress"] == 0.5
    assert update_of(owner, porch.id, "downloading")["update"]["progress"] == 0.5


def test_a_failed_update_is_shown_with_why(link, owner, porch, release):
    bell = started_update(link, owner, porch, release)

    bell.say("update-status", version=release["version"], state="failed", error="Not enough space")

    assert update_of(owner, porch.id, "failed")["update"]["error"] == "Not enough space"


def test_back_on_the_new_version_is_a_trial(link, owner, porch, release):
    """Kept if it is still on it once its own five-minute check has passed."""
    bell = started_update(link, owner, porch, release)
    bell.say("update-status", version=release["version"], state="rebooting")
    update_of(owner, porch.id, "rebooting")

    bell.hello(version=release["version"])

    assert update_of(owner, porch.id, "trial")["firmware"]["version"] == release["version"]


def test_back_on_the_old_version_is_a_rollback(link, owner, porch, release):
    """The new version failed its check and the doorbell went back. It is not
    offered that version again on its own, so the app says so."""
    bell = started_update(link, owner, porch, release)
    bell.say("update-status", version=release["version"], state="rebooting")
    update_of(owner, porch.id, "rebooting")

    bell.hello(version=RUNNING)

    assert update_of(owner, porch.id, "rolled-back")["failedVersion"] == release["version"]


# Wi-Fi


def test_a_scan_is_asked_of_the_doorbell_and_what_it_sees_passed_on(link, sockets, owner, porch):
    bell = bring_online(link, porch, owner)
    screen, _ = sockets.browser(owner, porch.id)
    seen = [{"ssid": "Home", "signal": 88, "secure": True}, {"ssid": "Cafe", "signal": 40, "secure": False}]

    expect(api(owner).post(f"/api/devices/{porch.id}/wifi/scan"), 202)
    bell.sent("wifi-scan")
    bell.say("wifi-networks", networks=seen, current="Home")

    shown = screen.next("wifi-networks")
    assert (shown["networks"], shown["current"]) == (seen, "Home")


def test_a_move_is_asked_of_the_doorbell_and_how_it_goes_passed_on(link, sockets, owner, porch):
    """Matched on the id the server gave, which the doorbell repeats."""
    bell = bring_online(link, porch, owner)
    screen, _ = sockets.browser(owner, porch.id)

    move = expect(
        api(owner).post(f"/api/devices/{porch.id}/wifi", json={"ssid": "Cafe", "psk": "correct horse"}), 202
    )

    asked = bell.sent("wifi-join")
    assert (asked["id"], asked["ssid"], asked["psk"]) == (move["id"], "Cafe", "correct horse")
    for state in ("joining", "connected"):
        bell.say("wifi-status", id=move["id"], state=state, ssid="Cafe", previous="Home")
        shown = screen.next("wifi-status")
        assert (shown["id"], shown["state"], shown["ssid"]) == (move["id"], state, "Cafe")


def test_a_doorbell_that_cannot_change_networks_is_409(link, owner, porch):
    """One that needs a software update first."""
    bring_online(link, porch, owner, wifi=False)

    expect_error(api(owner).post(f"/api/devices/{porch.id}/wifi/scan"), 409)
    expect_error(api(owner).post(f"/api/devices/{porch.id}/wifi", json={"ssid": "Cafe", "psk": ""}), 409)
