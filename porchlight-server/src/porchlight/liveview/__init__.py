"""Live view: watching and talking. Starting a view; the talk and recording
turns; the doorbell's channel and stream at Kinesis Video Streams. Moved
from Node in module 9 (2026-12-29), after the parts other modules needed
first: deleting a doorbell's channel and stream (module 7), making them when
the doorbell is issued its certificate (module 8).

What it holds lives as long as a connection does, so it is kept where every
copy sees it (shared/state.py), not in the database: each doorbell's call
and who is watching it (_sessions.py, run by _calls.py), the two turns
(_turns.py), and the timers of all of them, which a sweep runs once a second
(_sweep.py). The routes are _routes.py; KVS is _video.py.

The browsers' socket that carries this news, and `watching` and `leave`
back, is the screens package's; it calls the functions below. What the
doorbell says about its call comes through the worker's inbox reader.

Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

import logging
from collections.abc import Mapping
from typing import Any

from bson import ObjectId

from porchlight.liveview import _calls, _turns
from porchlight.liveview._routes import can_call, channel_of, router
from porchlight.liveview._sweep import EVERY, sweep_if_ours
from porchlight.liveview._video import Video, forget_video, is_client_id, prepare_video, video
from porchlight.shared.resources import Resources
from porchlight.shared.state import StateUnavailable

log = logging.getLogger(__name__)

# What the doorbell says.


async def call_status(r: Resources, doorbell: ObjectId, frame: Mapping[str, Any]) -> None:
    """Its live call (`call-status`): up, down or over. Best-effort, as in
    Node: while it is live the doorbell says so again at every ask, a minute
    apart, so one lost to Redis being away is said again soon."""
    try:
        await _calls.doorbell_status(r, doorbell, frame)
    except StateUnavailable as error:
        log.warning("%s's call status not kept: %s", doorbell, error)


async def doorbell_gone(r: Resources, doorbell: ObjectId) -> None:
    """It went offline: the call is over from its side whether or not the
    viewers know yet, so the talk turn goes with it. Best-effort: a turn
    left behind runs out within a minute."""
    try:
        await _turns.release_whoever_talks(r, doorbell)
    except StateUnavailable as error:
        log.warning("%s's talk turn not let go: %s", doorbell, error)


# What the screens need.


async def where_things_stand(r: Resources, doorbell: ObjectId) -> dict[str, object]:
    """For a screen that opens: who is recording, talking and watching, and
    whether the call is up, as its `hello-ok` shows them."""
    viewers, live = await _calls.viewers(r, doorbell)
    return {
        "recorder": await _turns.who_is_recording(r, doorbell),
        "talker": await _turns.who_is_talking(r, doorbell),
        "viewers": viewers,
        "callLive": live,
    }


async def renew(
    r: Resources,
    doorbell: ObjectId,
    client_id: str,
    user: ObjectId,
    socket: str,
    *,
    connected: bool,
    taking_back: tuple[str, str, str | None] | None = None,
) -> bool:
    """A viewer's `watching`. Whether it is (still) a session. With
    `taking_back` (the doorbell's name, its channel, the person's name) one
    this server doesn't know is opened again, if there is room."""
    adoption = _calls.adoption(*taking_back) if taking_back is not None else None
    return await _calls.change(
        r,
        doorbell,
        lambda c: c.renew(
            str(doorbell), client_id, str(user), socket, connected=connected, adoption=adoption
        ),
    )


async def leave(r: Resources, doorbell: ObjectId, client_id: str, user: ObjectId) -> None:
    """A viewer's `leave`."""
    await _calls.change(r, doorbell, lambda c: c.leave(client_id, str(user)))


async def socket_closed(r: Resources, doorbell: ObjectId, socket: str) -> None:
    """A screen's socket closed: the sessions renewed over it get a short grace."""
    await _calls.change(r, doorbell, lambda c: c.socket_closed(socket))


async def screen_gone(r: Resources, doorbell: ObjectId, user: ObjectId, *, still_here: bool) -> None:
    """A person's screen closed: a closed tab has stopped recording, and, unless
    they're still here on another screen, stopped talking. Closing the laptop
    they weren't talking on mustn't cut off the phone they are talking on;
    and if it was the phone, nothing is lost by waiting: the turn runs out on
    its own, and the next press takes it anyway."""
    if not still_here:
        await _turns.release_talk(r, doorbell, user)
    await _turns.release_recording(r, doorbell, user)


async def end_sessions_of(r: Resources, doorbell: ObjectId, user: ObjectId) -> None:
    """Someone removed from the doorbell: their viewer sessions end now."""
    await _calls.end_sessions_of(r, doorbell, user)


async def forget_calls(r: Resources, doorbell: ObjectId) -> None:
    """A deleted doorbell's live call goes, with nobody told."""
    await _calls.forget(r, doorbell)


async def start(r: Resources) -> None:
    """Run once when the api starts: the sweep of the calls' and turns' timers."""
    r.background.every(EVERY, lambda: sweep_if_ours(r), what="Live view sweep", first_after=EVERY)


__all__ = [
    "Video",
    "call_status",
    "can_call",
    "channel_of",
    "doorbell_gone",
    "end_sessions_of",
    "forget_calls",
    "forget_video",
    "is_client_id",
    "leave",
    "prepare_video",
    "renew",
    "router",
    "screen_gone",
    "socket_closed",
    "start",
    "video",
    "where_things_stand",
]
