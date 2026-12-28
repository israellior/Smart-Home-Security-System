"""Changing a doorbell's Wi-Fi from the app, while it is online, with Node's
answers word for word (controllers/wifiController.js, services/wifi.js):

    POST /api/devices/{device}/wifi/scan   what networks can it see
    POST /api/devices/{device}/wifi        move it to one

Only the owner may: a move changes the doorbell for everyone on it. Both
ask the doorbell through its link and answer at once (202). What it then
reports, the networks it sees and how the move goes, comes back through the
doorbells' inbox (module 8: `networks` and `move_status` below, Node's
services/wifi.js), and goes to everyone with the doorbell open as live
news, matched on the id answered here.

Nothing is stored. A Wi-Fi password passes through on its way to the
doorbell and is never written anywhere or logged: the access log has the
path only, and the link never logs a payload.

The doorbell does the careful part: it keeps its old network until the new
one has reached the server, and goes back to it if not (pi/porchlight-wifi.py
in the device repo). A doorbell whose network has gone can't be asked
anything; it raises its setup network after a restart, and the app says how.
"""

import logging
import uuid
from collections.abc import Mapping
from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, HTTPException

from porchlight.doorbells._access import NOT_FOUND, OwnerOf
from porchlight.doorbells._doorbells import Doorbell, Doorbells, Software
from porchlight.shared.database import js_finite, js_length, js_round, js_slice, js_string, js_trim
from porchlight.shared.doorbell_link import Delivery
from porchlight.shared.resources import Resources, resources

log = logging.getLogger(__name__)

OFFLINE = "The doorbell is offline."
UNSUPPORTED = "This doorbell needs a software update before it can change networks."
UNREACHABLE = "The doorbell could not be reached."
CHOOSE = "Choose a network"
BAD_PASSWORD = "A Wi-Fi password is 8 to 63 characters"  # noqa: S105  # an answer, not a password

MAX_SSID_BYTES = 32
"""An SSID's limit is in bytes, not characters (UTF-8, as Buffer.byteLength counts)."""

PASSWORD_LENGTHS = range(8, 64)
"""WPA2's: 8 to 63 characters. Empty is an open network."""

MAX_NETWORKS = 30
"""The most networks passed on from one scan."""

MAX_NETWORK_NAME = 32
"""In a scan, as Node checks it: in characters (UTF-16 units), not bytes."""

MAX_CURRENT = 64
MAX_TEXT = 300

MOVE_STATES = ("joining", "connected", "failed")

router = APIRouter()

JsonBody = Annotated[Any, Body()]
TheResources = Annotated[Resources, Depends(resources)]


async def _askable(r: Resources, owner: OwnerOf) -> Software:
    """The doorbell, if it can be asked: online, and new enough to change
    networks when asked (its last hello's `firmware.wifi`; a doorbell from
    before that would ignore the request)."""
    software = await Doorbells(r.db).software(owner.doorbell.id)
    if software is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if not software.online:
        raise HTTPException(status_code=409, detail=OFFLINE)
    if not software.can("wifi"):
        raise HTTPException(status_code=409, detail=UNSUPPORTED)
    return software


def _refused(delivery: Delivery) -> HTTPException:
    if delivery.reason == "offline":
        return HTTPException(status_code=409, detail=OFFLINE)
    return HTTPException(status_code=502, detail=UNREACHABLE)


@router.post("/api/devices/{device}/wifi/scan", status_code=202)
async def scan(owner: OwnerOf, r: TheResources) -> dict[str, bool]:
    """Ask the doorbell what it can see. The answer reaches the app as
    `wifi-networks` a few seconds later: a scan takes that long, and holding
    the request open for it would be the slow way round."""
    software = await _askable(r, owner)
    delivery = await r.link.send(software.device_id, {"type": "wifi-scan"}, online=software.online)
    if not delivery.sent:
        raise _refused(delivery)
    return {"ok": True}


@router.post("/api/devices/{device}/wifi", status_code=202)
async def join(owner: OwnerOf, r: TheResources, body: JsonBody = None) -> dict[str, str]:
    """Move the doorbell to another network. How it goes reaches the app as
    `wifi-status`, matched on the id answered here."""
    ssid, psk = _network(body)
    software = await _askable(r, owner)
    move = str(uuid.uuid4())
    delivery = await r.link.send(
        software.device_id,
        {"type": "wifi-join", "id": move, "ssid": ssid, "psk": psk},
        online=software.online,
    )
    if not delivery.sent:
        raise _refused(delivery)
    # The name of a network is no secret (Node logs it); the password never.
    log.info('Wi-Fi: %s asked to move to "%s"', software.device_id, ssid)
    return {"id": move}


def _network(body: object) -> tuple[str, str]:
    """The network asked for, checked as Node checks it: the SSID as given
    (not trimmed, but not blank), at most 32 bytes; the password missing is
    an open network, present it is 8 to 63 characters."""
    fields = cast(dict[str, Any], body) if isinstance(body, dict) else {}
    ssid = fields.get("ssid")
    # surrogatepass: a lone surrogate counts 3 bytes, as Buffer.byteLength counts it.
    if (
        not isinstance(ssid, str)
        or not js_trim(ssid)
        or len(ssid.encode("utf-8", "surrogatepass")) > MAX_SSID_BYTES
    ):
        raise HTTPException(status_code=400, detail=CHOOSE)
    # Node's `psk = ''` default is for a missing one only: null is refused.
    psk = fields.get("psk", "")
    if not isinstance(psk, str) or (psk and js_length(psk) not in PASSWORD_LENGTHS):
        raise HTTPException(status_code=400, detail=BAD_PASSWORD)
    return ssid, psk


async def networks(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """What the doorbell sees, after a scan (Node's relayNetworks): to everyone
    with it open, each network checked and tidied. Nothing is stored."""
    given = frame.get("networks")
    seen: list[dict[str, object]] = []
    for network in cast(list[object], given) if isinstance(given, list) else []:
        if len(seen) == MAX_NETWORKS:
            break
        fields = cast(dict[str, Any], network) if isinstance(network, dict) else {}
        ssid = fields.get("ssid")
        if not isinstance(ssid, str) or not ssid or js_length(ssid) > MAX_NETWORK_NAME:
            continue
        signal = fields.get("signal")
        seen.append(
            {
                "ssid": ssid,
                "signal": max(0, min(100, js_round(signal))) if js_finite(signal) else 0,
                "secure": fields.get("secure") is not False,
            }
        )
    current = frame.get("current")
    await r.news.tell(
        doorbell.id,
        {
            "type": "wifi-networks",
            "networks": seen,
            "current": js_slice(current, MAX_CURRENT) if isinstance(current, str) else None,
        },
    )


async def move_status(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """How a move is going (Node's relayStatus), matched by the app on the id
    the move was answered with. Logged once it has gone one way or the other."""
    state = frame.get("state")
    move = frame.get("id")
    if not isinstance(state, str) or state not in MOVE_STATES or not isinstance(move, str):
        return

    def text(value: object) -> str | None:
        return js_slice(value, MAX_TEXT) if isinstance(value, str) else None

    status: dict[str, object] = {
        "type": "wifi-status",
        "id": move,
        "state": state,
        "ssid": text(frame.get("ssid")),
        "previous": text(frame.get("previous")),
        "error": text(frame.get("error")),
    }
    if state != "joining":
        error = status["error"]
        log.info(
            'Wi-Fi: %s %s "%s"%s',
            doorbell.device_id,
            state,
            js_string(status["ssid"]),
            f" - {error}" if error else "",
        )
    await r.news.tell(doorbell.id, status)
