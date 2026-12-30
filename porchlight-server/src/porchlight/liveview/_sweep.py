"""The timers of every live call and turn, run once a second by whichever
copy holds the sweep's lease: whatever is due on the shared due list
(state.py) is done under its doorbell's lock. A copy that dies mid-sweep
leaves nothing half-done: each item is one change under one lock, and stays
due until it is done.

Node had a timer per session and turn in its own memory, exact to the
millisecond; these are exact to the second, which none of them needs better
than (the shortest is a ten-second linger).
"""

import logging
from datetime import timedelta

from bson import ObjectId
from bson.errors import InvalidId

from porchlight.liveview import _calls, _turns
from porchlight.shared.resources import Resources
from porchlight.shared.state import StateUnavailable, clock

log = logging.getLogger(__name__)

EVERY = timedelta(seconds=1)
LEASE = "live-sweep"
AT_ONCE = 100
"""The most done in one sweep; the rest are still due at the next."""


async def sweep_if_ours(r: Resources) -> None:
    if not await r.leases.claim(LEASE, lasting=EVERY):
        return
    try:
        due = await r.state.due(clock(), limit=AT_ONCE)
    except StateUnavailable as error:
        log.warning("Live view sweep: %s", error)
        return
    for what in due:
        await _do(r, what)


async def _do(r: Resources, what: str) -> None:
    kind, _, key = what.partition(":")
    try:
        doorbell = ObjectId(key)
    except InvalidId, TypeError:
        doorbell = None
    try:
        match kind:
            case "call" if doorbell is not None:
                await _calls.due(r, doorbell)
            case "talk" if doorbell is not None:
                await _turns.talk_due(r, doorbell)
            case "record" if doorbell is not None:
                await _turns.recording_due(r, doorbell)
            case _:
                # Nothing this server makes: not due again.
                log.warning("Live view sweep: %r is not one of ours, dropped", what)
                await r.state.schedule(what, None)
    except StateUnavailable as error:
        # Still due, so the next sweep tries again.
        log.warning("Live view sweep: %s not done: %s", what, error)
