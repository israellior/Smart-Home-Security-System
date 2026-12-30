"""The screens this copy holds: every browser socket open on it, by doorbell
(Node's signaling/registry.js), and what reaches them: news for their
doorbell, and orders to close some of them.

Each screen has its own outbox, written by its own task, so a slow phone
holds up nobody else, and a socket's frames go out in the order they were
told. A screen that has fallen this far behind is closed (1013), and its
app reconnects and starts again from where things stand.

Who has a doorbell open is also marked in the shared state, refreshed every
half minute, so another copy can tell that a person is still here on
another screen (the talk turn's rule). A copy that dies is forgotten within
MARK_LASTS.
"""

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import timedelta

from bson import ObjectId
from starlette.websockets import WebSocket

from porchlight import doorbells, liveview
from porchlight.shared.redis import EndMember, EndUser, ForgetDoorbell, Order
from porchlight.shared.resources import Resources
from porchlight.shared.state import StateUnavailable, clock

log = logging.getLogger(__name__)

CLOSE_UNAUTHORIZED = 4002
"""Refused or cut off for good: the app doesn't reconnect on this one."""
CLOSE_NO_HELLO = 4003
CLOSE_TRY_LATER = 1013
"""Not now, ask again: the opposite of 4002, so a standard code."""
CLOSE_WRONG_WAY = 1008
"""Not here: a doorbell from before IoT Core saying hello on this socket.
Not 4002, which a doorbell takes as a dead credential and stops for good."""

OUTBOX = 256
"""Frames waiting for one screen. News comes a few a minute; a screen this
far behind isn't reading."""

MARK_EVERY = timedelta(seconds=30)
MARK_LASTS = 90.0


@dataclass(frozen=True)
class _Close:
    code: int
    reason: str


@dataclass(eq=False)
class Screen:
    """One browser's socket, once its hello is let in."""

    doorbell: ObjectId
    user: ObjectId
    socket: WebSocket
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    """Names it to the sessions it renews, across copies."""
    last_take_back: float = -1e9
    """When it last asked to take back a session the server didn't know."""
    _outbox: asyncio.Queue[dict[str, object] | _Close] = field(
        default_factory=lambda: asyncio.Queue[dict[str, object] | _Close](OUTBOX)
    )
    _held: list[dict[str, object]] | None = field(default_factory=list[dict[str, object]])
    """News that came before its hello-ok, sent after it."""
    _closing: bool = False

    @property
    def mark(self) -> str:
        return f"{self.user}:{self.id}"

    def send(self, frame: dict[str, object]) -> None:
        """Queues a frame for it. Never waits."""
        if self._held is not None:
            self._held.append(frame)
            return
        self._put(frame)

    def greet(self, hello_ok: dict[str, object]) -> None:
        """Its hello-ok, then whatever news came while it was being made."""
        held, self._held = self._held or [], None
        self._put(hello_ok)
        for frame in held:
            self._put(frame)

    def close(self, code: int, reason: str) -> None:
        """Closes it, after what is already queued."""
        if self._closing:
            return
        self._closing = True
        try:
            self._outbox.put_nowait(_Close(code, reason))
        except asyncio.QueueFull:
            # The writer is far behind: whatever is queued can wait no longer.
            self._drain()
            self._outbox.put_nowait(_Close(code, reason))

    def _put(self, frame: dict[str, object]) -> None:
        if self._closing:
            return
        try:
            self._outbox.put_nowait(frame)
        except asyncio.QueueFull:
            log.warning("A screen on %s fell %d frames behind; closing it", self.doorbell, OUTBOX)
            self.close(CLOSE_TRY_LATER, "Too far behind")

    def _drain(self) -> None:
        while not self._outbox.empty():
            self._outbox.get_nowait()

    async def write(self) -> None:
        """Sends what is queued until it is closed or the socket goes. Its own task."""
        while True:
            item = await self._outbox.get()
            try:
                if isinstance(item, _Close):
                    await self.socket.close(item.code, item.reason)
                    return
                await self.socket.send_text(json.dumps(item, separators=(",", ":")))
            except Exception:  # a socket that went between frames; its reader cleans up
                return


class Screens:
    """This copy's screens, by doorbell. One per app (Resources.per_app)."""

    def __init__(self, r: Resources) -> None:
        self._r = r
        self._rooms: dict[ObjectId, set[Screen]] = {}

    def add(self, screen: Screen) -> None:
        self._rooms.setdefault(screen.doorbell, set()).add(screen)

    def remove(self, screen: Screen) -> bool:
        """Whether it was here."""
        room = self._rooms.get(screen.doorbell)
        if room is None or screen not in room:
            return False
        room.discard(screen)
        if not room:
            del self._rooms[screen.doorbell]
        return True

    def on(self, doorbell: ObjectId) -> list[Screen]:
        return list(self._rooms.get(doorbell, ()))

    def of_user(self, user: ObjectId) -> list[Screen]:
        return [screen for room in self._rooms.values() for screen in room if screen.user == user]

    def count(self) -> int:
        return sum(len(room) for room in self._rooms.values())

    # Who is here, across copies.

    async def marked(self, screen: Screen) -> None:
        await self._mark(screen)

    async def unmarked(self, screen: Screen) -> None:
        try:
            await self._r.state.unmark(_group(screen.doorbell), screen.mark)
        except StateUnavailable as error:
            log.warning("Could not unmark a screen on %s: %s", screen.doorbell, error)

    async def refresh(self) -> None:
        """Every half minute: this copy's screens are still here."""
        for room in list(self._rooms.values()):
            for screen in list(room):
                await self._mark(screen)

    async def _mark(self, screen: Screen) -> None:
        try:
            await self._r.state.mark(_group(screen.doorbell), screen.mark, until=clock() + MARK_LASTS)
        except StateUnavailable as error:
            log.warning("Could not mark a screen on %s: %s", screen.doorbell, error)

    async def still_here(self, doorbell: ObjectId, user: ObjectId, *, besides: Screen) -> bool:
        """Whether `user` has the doorbell open on another screen, on any copy."""
        if any(screen.user == user and screen is not besides for screen in self.on(doorbell)):
            return True
        try:
            members = await self._r.state.marked(_group(doorbell), at=clock())
        except StateUnavailable as error:
            # Then the turn stays until it runs out, which costs a minute at most.
            log.warning("Could not tell who else is on %s: %s", doorbell, error)
            return True
        return any(member.startswith(f"{user}:") and member != besides.mark for member in members)

    # What reaches them.

    async def news(self, doorbell: str, frame: dict[str, object]) -> None:
        """One frame to every screen here with this doorbell open."""
        if not ObjectId.is_valid(doorbell):
            return
        for screen in self.on(ObjectId(doorbell)):
            screen.send(frame)

    async def order(self, order: Order) -> None:
        """What only the holder of a screen can do, and the shared parts that
        go with it (every copy does those; each is the same done twice)."""
        match order:
            case EndMember(doorbell=doorbell, user=user):
                # 4002: their next hello would be refused anyway. A picture
                # they already have is AWS's, and goes when the call does.
                await _shared(liveview.end_sessions_of(self._r, doorbell, user), f"ending {user}'s views")
                for screen in self.on(doorbell):
                    if screen.user == user:
                        screen.close(CLOSE_UNAUTHORIZED, "Removed from this doorbell")
            case EndUser(user=user, reason=reason):
                # 4002 because it is the truth: the token that socket was
                # opened with no longer verifies.
                for screen in self.of_user(user):
                    screen.close(CLOSE_UNAUTHORIZED, reason or "Signed out")
            case ForgetDoorbell(doorbell=doorbell):
                await _shared(liveview.forget_calls(self._r, doorbell), f"forgetting {doorbell}'s call")
                await doorbells.forget_link(self._r, doorbell)
            case _:
                pass


def _group(doorbell: ObjectId) -> str:
    return f"screens:{doorbell}"


async def _shared(work: Awaitable[None], what: str) -> None:
    try:
        await work
    except StateUnavailable as error:
        log.warning("Orders: %s failed: %s", what, error)


def screens_of(r: Resources) -> Screens:
    """This app's screens (one per app)."""
    return r.per_app(Screens)
