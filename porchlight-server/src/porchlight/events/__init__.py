"""Events & clips: what happened at a door. Moved from Node on 2026-12-25:
the Activity list, an event raised in the app, saving and unsaving, a clip's
playback link, the doorbell's clip upload (grant and confirm), and the
hourly clean-up of what nobody saved.

Still in Node: the doorbells' alerts that arrive through IoT Core (the inbox
reader stores them, with the same rules as ingest here, and pushes them),
recordings made from the live view (they need the recording turn, which
moves with Live view), and the unread counts on the doorbell list.

Live news goes to the browsers through Redis (shared/redis.py): Node holds
their sockets and passes it on. Other modules use only what this file
exports. The package's other files are private (named _like_this.py), and
`lint-imports` checks that.
"""

from porchlight.events._clips import Clips
from porchlight.events._events import Events
from porchlight.events._retention import EVERY, FIRST_AFTER, sweep_if_ours
from porchlight.events._routes import made_bucket, router
from porchlight.shared.resources import Resources


async def start(r: Resources) -> None:
    """Run once when the api starts: the indexes, as Node makes them; the
    bucket's client, so no request waits for it to be made; and the hourly
    clean-up's timer."""
    await Events(r.db).prepare()
    await Clips(r.db).prepare()
    bucket = made_bucket(r)
    r.background.every(
        EVERY, lambda: sweep_if_ours(r, bucket), what="Retention sweep", first_after=FIRST_AFTER
    )


__all__ = ["router", "start"]
