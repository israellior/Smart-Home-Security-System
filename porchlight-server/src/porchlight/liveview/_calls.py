"""The live calls through KVS: the sessions machine (_sessions.py) run
against what every copy shares, and wired to AWS, the doorbell, the screens
and the talk turn (Node's services/media/calls.js).

Each change is one round: the doorbell's lock, its call read, the change,
the call saved with when it is next due (or removed), the lock let go; then
what the change said to do. Nothing slow happens under the lock: KVS, the
doorbell and the screens are reached after it.

Also the doorbell's side: what it says about its call (`call-status`,
through the worker's inbox reader). Node's screens until the switch still
hear it as an order (module 8); the copies keep it here.
"""

import logging
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any

from bson import ObjectId

from porchlight import doorbells
from porchlight.liveview import _turns
from porchlight.liveview._sessions import (
    Adoption,
    AskForCall,
    Call,
    Change,
    Effect,
    EndCall,
    JoinViewer,
    SessionEnded,
    TellLive,
    TellViewers,
    dumps,
    loads,
    next_due,
    session_of,
    viewers_of,
)
from porchlight.liveview._video import doorbell_video, video
from porchlight.shared.database import js_length
from porchlight.shared.redis import CallStatus
from porchlight.shared.resources import Resources
from porchlight.shared.state import clock

log = logging.getLogger(__name__)

CALL_LASTS = timedelta(hours=1)
"""How long a call is kept untouched before Redis drops it: far past any of
its timers, so only a call every copy forgot goes this way."""

CALL_STATES = ("live", "down", "ended")
MAX_SESSION = 64
"""A storage session's id, in UTF-16 units as Node counts them; longer is no session."""


def name_of(doorbell: ObjectId | str) -> str:
    return f"call:{doorbell}"


async def read(r: Resources, doorbell: ObjectId) -> Call | None:
    """The call as it stands, without the lock: for showing it."""
    return loads(await r.state.read(name_of(doorbell)))


async def change[T](r: Resources, doorbell: ObjectId, how: Callable[[Change], T]) -> T:
    """Runs `how` on the doorbell's call under its lock, saves it, then does
    what it said. Raises StateUnavailable when Redis can't be asked (nothing
    was changed then), and whatever `how` raises (nor then)."""
    key = name_of(doorbell)
    async with r.state.locked(str(doorbell)):
        made = Change(loads(await r.state.read(key)), clock())
        answer = how(made)
        if made.call is None:
            await r.state.remove(key)
        else:
            await r.state.write(key, dumps(made.call), lasting=CALL_LASTS)
        await r.state.schedule(key, next_due(made.call))
    await carry_out(r, doorbell, made.effects)
    return answer


async def carry_out(r: Resources, doorbell: ObjectId, effects: list[Effect]) -> None:
    """What a change said to do, in its order. Each is best-effort, as in
    Node: what fails is logged, and the next renewal or ask tries again."""
    for effect in effects:
        match effect:
            case AskForCall(device_id=device_id):
                message = {
                    "type": "viewer-requested",
                    "peer": "kvs",
                    "video": doorbell_video(r.settings, device_id),
                }
                # Held for a doorbell that is away, briefly: whether it is online doesn't matter.
                sent = await r.link.send(device_id, message, online=True)
                if not sent.sent:
                    log.warning("Could not ask %s for its call (%s)", device_id, sent.reason)
            case EndCall(device_id=device_id):
                online = await _online(r, doorbell)
                sent = await r.link.send(device_id, {"type": "call-end"}, online=online)
                if not sent.sent and sent.reason != "offline":
                    log.warning("Could not end %s's call (%s)", device_id, sent.reason)
            case JoinViewer():
                r.background.start(_join(r, doorbell, effect), what=f"Joining a viewer to {doorbell}'s call")
            case TellViewers(viewers=viewers):
                await r.news.tell(doorbell, {"type": "viewers", "viewers": viewers})
            case TellLive(live=live):
                await r.news.tell(doorbell, {"type": "call-live", "live": live})
            case SessionEnded(user_id=user_id, client_id=client_id):
                # Only their own session's turn: the same person still
                # talking on another screen keeps it.
                await _turns.release_talk(r, doorbell, user_id, identity=client_id)


async def _online(r: Resources, doorbell: ObjectId) -> bool:
    """Whether the doorbell is online, as stored; False if that can't be read."""
    try:
        found = await doorbells.software(r.db, doorbell)
    except Exception as error:  # best-effort: the doorbell ends an unrenewed call itself
        log.warning("Could not read whether %s is online: %s", doorbell, error)
        return False
    return found is not None and found.online


async def _join(r: Resources, doorbell: ObjectId, join: JoinViewer) -> None:
    try:
        await video(r).join(join.channel_arn, join.client_id)
    except Exception as error:  # tried again on its next renewal, every few seconds while it has no picture
        log.warning("Could not join a viewer to %s's call: %s %s", doorbell, type(error).__name__, error)
    finally:
        await change(r, doorbell, lambda c: c.join_done(join.client_id, join.since))


# For the screens and the routes.


async def viewers(r: Resources, doorbell: ObjectId) -> tuple[list[dict[str, str]], bool]:
    """Who is watching, and whether the call is up."""
    call = await read(r, doorbell)
    return viewers_of(call), call is not None and call.live


async def belongs_to(r: Resources, doorbell: ObjectId, client_id: str, user_id: ObjectId) -> bool:
    """Whether `client_id` is one of this person's sessions on the doorbell."""
    return session_of(await read(r, doorbell), client_id, str(user_id)) is not None


async def doorbell_status(r: Resources, doorbell_id: ObjectId, frame: Mapping[str, Any]) -> None:
    """`call-status` from the doorbell (Node's handleCallStatus, checked as it
    checks it): to Node for its screens until it stops, and to the call here.
    A state that isn't one goes nowhere."""
    state = frame.get("state")
    if not isinstance(state, str) or state not in CALL_STATES:
        return
    session = frame.get("session")
    if not isinstance(session, str) or js_length(session) > MAX_SESSION:
        session = None
    await r.orders.give(CallStatus(doorbell=doorbell_id, state=state, session=session))
    await change(r, doorbell_id, lambda c: c.doorbell_status(state, session))


async def end_sessions_of(r: Resources, doorbell: ObjectId, user: ObjectId) -> None:
    """Someone removed from the doorbell: their sessions end now."""
    await change(r, doorbell, lambda c: c.end_sessions_of(str(user)))


async def forget(r: Resources, doorbell: ObjectId) -> None:
    """A deleted doorbell's call goes, with nobody told: there is no doorbell
    left to tell, and the viewers' pictures stop with its KVS channel."""
    await change(r, doorbell, lambda c: c.forget())


async def due(r: Resources, doorbell: ObjectId) -> None:
    """For the sweep: whatever of the call's timers has come."""
    await change(r, doorbell, lambda c: c.due())


def adoption(device_id: str, channel_arn: str, name: str | None) -> Adoption:
    return Adoption(device_id=device_id, channel_arn=channel_arn, name=name)
