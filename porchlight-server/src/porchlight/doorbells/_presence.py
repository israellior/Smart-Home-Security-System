"""Whether a doorbell on IoT Core is connected, from the connect and
disconnect events IoT Core publishes for every client: Node's
devicelink/presence.js, rule for rule (module 8).

Those events are not tidy. They can arrive out of order and twice, and
their timestamps are approximate. What orders them is `versionNumber`: it
rises with every connection of a client, and a connection's connect and
disconnect carry the same one. It also goes back to 0 once a client has
been away for about an hour.

So an event replaces what is stored only if it is newer:

- Close in time to what is stored (within RESET_GAP), the version decides:
  higher wins, and on the same version the disconnect wins (the same
  connection ending). This is the case that matters most: a doorbell that
  reconnects gets its old connection thrown out, and that old connection's
  disconnect can land after the new connect, even with a later timestamp.
  Its lower version is what says it is old.
- Far apart in time, time decides. A counter that resets after an hour away
  can't order a doorbell's yesterday against its today, and a doorbell back
  from two hours unplugged connects as version 0.

A duplicate is not newer by either rule, so it changes nothing. The rule is
the filter of one write (Doorbells.presence_if_newer), so it holds with any
number of readers handling events at once.

What follows a change (module 9): the screens told, and the doorbell's
last signal reading dropped, since it described the connection that went
(or one that a reconnect replaced, whose disconnect may not have come yet).
The talk turn goes on a disconnect too, which is Live view's (the inbox
reader asks it). Node is still given the order for the screens on it, until
it stops; those screens are told twice meanwhile, which the app takes the same.

The signal reading is here too: kept for a screen that opens later, and
passed to those open now, at most every five seconds (Node's handleLink).
"""

import enum
import json
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, cast

from bson import ObjectId

from porchlight.doorbells._doorbells import Doorbell, Doorbells
from porchlight.shared.database import MISSING, js_finite, js_round
from porchlight.shared.redis import DoorbellPresence, LinkReading
from porchlight.shared.resources import Resources
from porchlight.shared.state import StateUnavailable, clock

log = logging.getLogger(__name__)

MAX_SSID_BYTES = 32
"""802.11's limit; anything longer is not a network's name."""

RSSI = (-120, 0)
"""A signal strength in dBm that means something."""

LINK_EVERY = 5.0
"""The bridge reports on a change of a few dB, at most every half minute.
Anything faster isn't a doorbell reporting its signal, and each reading
goes to every screen open on it."""

LINK_KEPT = timedelta(days=7)
"""How long a reading is kept without a new one: it is dropped on every
connect and disconnect, so this only clears up after a doorbell deleted."""

RESET_GAP = timedelta(minutes=30)
"""Wide enough for any reordering the queue does, which is seconds; narrow
enough never to reach the hour after which the counter resets."""


class Presence(enum.Enum):
    CONNECTED = "connected"
    """It changed: the doorbell is online now."""
    DISCONNECTED = "disconnected"
    """It changed: the doorbell is away now."""
    UNCHANGED = "unchanged"
    """Newer, but said what was already true."""
    STALE = "stale"
    """Not newer than what is stored: nothing changed."""


async def apply_presence(
    r: Resources, doorbell_id: ObjectId, *, connected: bool, version: int, at: datetime
) -> Presence:
    """Applies one connect or disconnect. Raises on a database error, for the
    inbox to try again."""
    before = await Doorbells(r.db).presence_if_newer(
        doorbell_id, connected=connected, version=version, at=at, near=RESET_GAP
    )
    if before is None:
        return Presence.STALE
    if before == connected:
        return Presence.UNCHANGED
    await r.orders.give(DoorbellPresence(doorbell=doorbell_id, connected=connected))
    await forget_link(r, doorbell_id)
    await r.news.tell(doorbell_id, {"type": "presence", "connected": connected})
    return Presence.CONNECTED if connected else Presence.DISCONNECTED


def _link_name(doorbell_id: ObjectId) -> str:
    return f"link:{doorbell_id}"


async def link_of(r: Resources, doorbell_id: ObjectId) -> tuple[int | None, str | None]:
    """Its last signal reading, as a screen that opens is shown it: rssi in
    dBm and the network's name, each None when there's none."""
    saved = await r.state.read(_link_name(doorbell_id))
    if saved is None:
        return None, None
    try:
        reading = cast(dict[str, Any], json.loads(saved))
    except ValueError:
        return None, None
    rssi, ssid = reading.get("rssi"), reading.get("ssid")
    return (rssi if isinstance(rssi, int) else None), (ssid if isinstance(ssid, str) else None)


async def forget_link(r: Resources, doorbell_id: ObjectId) -> None:
    """Its reading goes (a connection changed, or the doorbell was deleted).
    Best-effort: a reading left behind is replaced by the next."""
    try:
        await r.state.remove(_link_name(doorbell_id))
    except StateUnavailable as error:
        log.warning("Could not drop %s's signal reading: %s", doorbell_id, error)


async def link_reading(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """Its Wi-Fi signal, every half minute or so from the doorbell's bridge
    (Node's handleLink): checked as Node checks it, kept for screens that
    open later and passed to those open now, at most every five seconds.
    Node is handed it too, for its own screens until it stops. A reading
    that isn't one goes nowhere."""
    # Null is "no reading"; left out, it is no message at all, as in Node.
    rssi = frame.get("rssi", MISSING)
    if rssi is not None and not (js_finite(rssi) and RSSI[0] <= rssi <= RSSI[1]):
        return
    ssid = frame.get("ssid")
    if not isinstance(ssid, str) or not ssid or len(ssid.encode("utf-8", "surrogatepass")) > MAX_SSID_BYTES:
        ssid = None
    await r.orders.give(LinkReading(doorbell=doorbell.id, rssi=rssi, ssid=ssid))

    value = None if rssi is None else js_round(rssi)
    at = clock()
    try:
        last = await r.state.read(_link_name(doorbell.id))
        said = cast(dict[str, Any], json.loads(last)).get("at") if last is not None else None
        if isinstance(said, int | float) and at - said < LINK_EVERY:
            return
        reading = {"rssi": value, "ssid": ssid, "at": at}
        await r.state.write(_link_name(doorbell.id), json.dumps(reading), lasting=LINK_KEPT)
    except (StateUnavailable, ValueError, AttributeError) as error:
        # Best-effort, as the news itself: the next reading comes soon.
        log.warning("Could not keep %s's signal reading: %s", doorbell.device_id, error)
        return
    await r.news.tell(doorbell.id, {"type": "link", "rssi": value, "ssid": ssid})
