"""/signal: the app's live line to the server (Node's signaling/index.js,
authenticate.js and registry.js, rule for rule; module 9).

It carries news out to anyone with a doorbell open (alerts, clips, saves,
presence, the Wi-Fi signal, who is watching, talking or recording) and a KVS
viewer's `watching` and `leave` in. It carries no media, nor the call's own
signaling: that goes between the browser and AWS.

Browsers only. A browser says `hello` with the person's access token and the
doorbell's id within ten seconds (else 4003), and is let in with where things
stand (`hello-ok`), or refused with `hello-error` and 4002, which the app
doesn't reconnect on. A failure that is the server's is 1013, which it does.
A doorbell from before IoT Core saying hello here is told it is the wrong way
(1008). Frames are 64 KiB at most (1009, uvicorn's), and the socket is
pinged every half minute; one that doesn't answer for a minute is dropped
(uvicorn's settings, api.py).

What each frame means is routed below; anything else is ignored, as a
browser has no business inventing doorbell presses.
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from bson import ObjectId
from fastapi import APIRouter
from starlette.websockets import WebSocket

from porchlight import accounts, doorbells, liveview
from porchlight.screens._registry import (
    CLOSE_NO_HELLO,
    CLOSE_TRY_LATER,
    CLOSE_UNAUTHORIZED,
    CLOSE_WRONG_WAY,
    Screen,
    Screens,
    screens_of,
)
from porchlight.shared.database import MISSING, js_string
from porchlight.shared.resources import Document, Resources
from porchlight.shared.state import StateUnavailable

log = logging.getLogger(__name__)

HELLO_WITHIN = 10.0
"""A socket that connects and says nothing is broken or probing."""

TAKE_BACK_EVERY = 5.0
"""How often one socket may ask to open again a session the server doesn't
know: each costs lookups, and a browser renewing one that ended is told so."""

HARDWARE_ROLES = ("device", "pi")
"""The roles a doorbell's processes used to sign in with."""
ROLE_BROWSER = "browser"
WRONG_WAY = "Doorbells connect through AWS IoT Core"
MISSING_SIGN_IN = "A token is required"
INVALID = "Invalid or expired token"
NOT_FOUND = "Device not found"

router = APIRouter()


@dataclass(frozen=True)
class _Refused:
    error: str


@router.websocket("/signal")
async def signal(socket: WebSocket) -> None:
    r = cast(Resources, socket.app.state.resources)
    screens = screens_of(r)
    await socket.accept()
    screen: Screen | None = None
    writer: asyncio.Task[None] | None = None
    try:
        give_up = asyncio.get_running_loop().time() + HELLO_WITHIN
        while screen is None:
            try:
                async with asyncio.timeout_at(give_up):
                    message = await socket.receive()
            except TimeoutError:
                await socket.close(CLOSE_NO_HELLO, "No hello")
                return
            if message["type"] == "websocket.disconnect":
                return
            frame = _frame(message)
            # Nothing before the hello but the hello.
            if frame is None or frame.get("type") != "hello":
                continue
            screen = await _hello(r, screens, socket, frame)
            if screen is None:
                return
            writer = asyncio.get_running_loop().create_task(screen.write())

        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                return
            frame = _frame(message)
            if frame is not None:
                await _route(r, screen, frame)
    finally:
        if writer is not None:
            writer.cancel()
        if screen is not None:
            # In a task of its own, so a handler cancelled as it closes (the
            # server shutting down) still lets go of what the screen held.
            await asyncio.shield(r.background.start(_closed(r, screens, screen), what="A screen closing"))


def _frame(message: Mapping[str, Any]) -> dict[str, Any] | None:
    """A frame as Node reads one: JSON with a string `type`, or nothing."""
    raw = message.get("text")
    if raw is None:
        data = message.get("bytes")
        raw = data.decode("utf-8", "replace") if isinstance(data, bytes) else None
    if raw is None:
        return None
    try:
        frame = json.loads(raw)
    except ValueError:
        return None  # not JSON: nothing to answer and nothing to say
    if not isinstance(frame, dict) or not isinstance(cast(dict[str, Any], frame).get("type"), str):
        return None
    return cast(dict[str, Any], frame)


async def _refuse(socket: WebSocket, error: str, code: int, reason: str) -> None:
    await socket.send_text(json.dumps({"type": "hello-error", "error": error}))
    await socket.close(code, reason)


async def _hello(r: Resources, screens: Screens, socket: WebSocket, frame: dict[str, Any]) -> Screen | None:
    """Lets the socket in as a screen, or refuses it (and closes it)."""
    role = frame.get("role", MISSING)
    # A doorbell from before IoT Core: refused before anything is looked up,
    # and with 1008, not 4002. Its credential is fine; only the way in moved.
    if role in HARDWARE_ROLES:
        await _refuse(socket, WRONG_WAY, CLOSE_WRONG_WAY, WRONG_WAY)
        return None
    try:
        result = (
            await authenticate(r, frame)
            if role == ROLE_BROWSER
            else _Refused(f'Unknown role "{js_string(role)}"')
        )
    except Exception as error:  # the server's, and not a refusal: the app asks again
        log.error("Signaling authentication failed transiently: %s %s", type(error).__name__, error)
        await socket.close(CLOSE_TRY_LATER, "Try again later")
        return None
    if isinstance(result, _Refused):
        await _refuse(socket, result.error, CLOSE_UNAUTHORIZED, "Unauthorized")
        return None

    document, user = result
    screen = Screen(doorbell=document["_id"], user=user, socket=socket)
    # Here first, so no news is missed; held until the hello-ok, so none
    # comes before it.
    screens.add(screen)
    await screens.marked(screen)
    screen.greet(await _hello_ok(r, document))
    return screen


async def authenticate(r: Resources, frame: dict[str, Any]) -> tuple[Document, ObjectId] | _Refused:
    """A browser's hello into "this socket may watch that doorbell", as
    requireDeviceAccess checks a request: the doorbell's whole document and
    the person, or why not. A failure that is the server's raises."""
    token = frame.get("token")
    if not isinstance(token, str) or not token:
        return _Refused(MISSING_SIGN_IN)
    # The same check every request gets, "signed out everywhere" included.
    caller = await accounts.signed_in(r, token)
    if caller is None:
        return _Refused(INVALID)
    # The id the app holds, not the hardware's name. The same answer for an
    # id that can't be one, a doorbell that isn't there and one that isn't
    # theirs, so nobody can find out which doorbells exist.
    device = frame.get("deviceId")
    if not isinstance(device, str) or not ObjectId.is_valid(device):
        return _Refused(NOT_FOUND)
    doorbell = ObjectId(device)
    if await doorbells.role_of(r.db, doorbell, caller.user_id) is None:
        return _Refused(NOT_FOUND)
    document = await doorbells.document(r.db, doorbell)
    if document is None:
        return _Refused(NOT_FOUND)
    return document, caller.user_id


async def _hello_ok(r: Resources, document: Document) -> dict[str, object]:
    """Where things stand, so the app shows it at once instead of waiting for
    the next change: a viewer arriving mid-recording sees the button taken."""
    doorbell = document["_id"]
    try:
        live = await liveview.where_things_stand(r, doorbell)
        rssi, ssid = await doorbells.link_of(r, doorbell)
    except StateUnavailable as error:
        # The screen still opens; the next change shows what this couldn't.
        log.warning("Where things stand on %s couldn't be read: %s", doorbell, error)
        live: dict[str, object] = {"recorder": None, "talker": None, "viewers": [], "callLive": False}
        rssi, ssid = None, None
    return {
        "type": "hello-ok",
        "role": ROLE_BROWSER,
        "deviceId": document.get("deviceId") or None,
        "device": str(doorbell),
        "connected": doorbells.software_of(document).online,
        **live,
        "rssi": rssi,
        "ssid": ssid,
    }


async def _route(r: Resources, screen: Screen, frame: dict[str, Any]) -> None:
    match frame["type"]:
        case "watching":
            await _watching(r, screen, frame)
        case "leave":
            client_id = frame.get("clientId")
            if liveview.is_client_id(client_id):
                await _quietly(liveview.leave(r, screen.doorbell, client_id, screen.user), "leave")
        case "ping":
            screen.send({"type": "pong"})
        case _:
            pass


async def _watching(r: Resources, screen: Screen, frame: dict[str, Any]) -> None:
    """A KVS viewer's `watching { clientId, connected }`: its socket to the
    channel is open, and whether it has a picture. Sent every few seconds
    until it has one, then every thirty.

    A session the server doesn't know (it was forgotten, or Redis lost it) is
    opened again under the same client ID, if the person is still a member,
    the doorbell still takes calls, and there is room. Otherwise the browser
    is told `watch-ended`, and stops."""
    client_id = frame.get("clientId")
    if not liveview.is_client_id(client_id):
        return
    connected = frame.get("connected") is True
    try:
        if await liveview.renew(r, screen.doorbell, client_id, screen.user, screen.id, connected=connected):
            return
    except StateUnavailable as error:
        log.warning("A viewer's renewal on %s: %s", screen.doorbell, error)
        return

    at = time.monotonic()
    if at - screen.last_take_back < TAKE_BACK_EVERY:
        return
    screen.last_take_back = at
    taken_back = False
    try:
        document = await doorbells.document(r.db, screen.doorbell)
        belongs = await doorbells.role_of(r.db, screen.doorbell, screen.user) is not None
        if document is not None and belongs and liveview.can_call(r.settings, document):
            channel_arn = await liveview.channel_of(r, liveview.video(r), document)
            name = await accounts.name_of(r.db, screen.user)
            taken_back = await liveview.renew(
                r,
                screen.doorbell,
                client_id,
                screen.user,
                screen.id,
                connected=connected,
                taking_back=(str(document.get("deviceId")), channel_arn, name),
            )
    except Exception as error:  # ours, and it may pass: the next renewal asks again
        log.error(
            "Could not take back a viewer session on %s: %s %s", screen.doorbell, type(error).__name__, error
        )
        return
    if not taken_back:
        screen.send({"type": "watch-ended", "clientId": client_id})


async def _closed(r: Resources, screens: Screens, screen: Screen) -> None:
    """The socket closed. Its viewer sessions get a short grace rather than
    ending: it coming back mustn't cost a picture that never depended on it.
    A viewer whose socket drops has stopped talking and recording, whether
    they said so or not (closing the tab is the ordinary way a turn ends)."""
    removed = screens.remove(screen)
    await screens.unmarked(screen)
    await _quietly(liveview.socket_closed(r, screen.doorbell, screen.id), "closing a socket")
    if removed:
        still_here = await screens.still_here(screen.doorbell, screen.user, besides=screen)
        await _quietly(
            liveview.screen_gone(r, screen.doorbell, screen.user, still_here=still_here), "a screen's turns"
        )


async def _quietly(work: Awaitable[None], what: str) -> None:
    try:
        await work
    except StateUnavailable as error:
        log.warning("Signaling: %s failed: %s", what, error)
