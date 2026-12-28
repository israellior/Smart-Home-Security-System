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

What follows a change is Node's while it holds the screens and the live
calls (module 9): the presence frame to the screens, the last signal
reading dropped, the talk button let go. It is given the order.
"""

import enum
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from bson import ObjectId

from porchlight.doorbells._doorbells import Doorbell, Doorbells
from porchlight.shared.database import MISSING, js_finite
from porchlight.shared.redis import DoorbellPresence, LinkReading
from porchlight.shared.resources import Resources

MAX_SSID_BYTES = 32
"""802.11's limit; anything longer is not a network's name."""

RSSI = (-120, 0)
"""A signal strength in dBm that means something."""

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
    return Presence.CONNECTED if connected else Presence.DISCONNECTED


async def link_reading(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """Its Wi-Fi signal, every half minute or so from the doorbell's bridge
    (Node's handleLink): checked as Node checks it, and handed to Node, which
    keeps the latest for screens that open later and passes it to those open
    now, at most every five seconds. A reading that isn't one goes nowhere."""
    # Null is "no reading"; left out, it is no message at all, as in Node.
    rssi = frame.get("rssi", MISSING)
    if rssi is not None and not (js_finite(rssi) and RSSI[0] <= rssi <= RSSI[1]):
        return
    ssid = frame.get("ssid")
    if not isinstance(ssid, str) or not ssid or len(ssid.encode("utf-8", "surrogatepass")) > MAX_SSID_BYTES:
        ssid = None
    await r.orders.give(LinkReading(doorbell=doorbell.id, rssi=rssi, ssid=ssid))
