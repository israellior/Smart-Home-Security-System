"""Events & clips: what happened at a door. Moved from Node on 2026-12-25:
the Activity list, an event raised in the app, saving and unsaving, a clip's
playback link, the doorbell's clip upload (grant and confirm), and the
hourly clean-up of what nobody saved.

The doorbells' alerts that arrive through IoT Core came in module 8
(_from_doorbell.py): the devicelink package's inbox reader hands them here,
and they are stored by the same rules as ingest. Recordings made from the
live view came in module 9 (_recordings.py; the recording turn itself is
Live view's). The unread counts on the doorbell list are
counted here (`unread_counts`) and shown by Doorbells, which can't import
this module (this one imports it), so api.py hands the counter over. A
deleted doorbell's clips and events go through `forget_clips` and
`forget_events` (module 7), which the removals package calls in Node's
order.

Live news goes to the browsers through Redis (shared/redis.py): whichever
copy holds their sockets passes it on (the screens package). Other modules use only what this file
exports. The package's other files are private (named _like_this.py), and
`lint-imports` checks that.
"""

from collections.abc import Sequence
from datetime import datetime

from bson import ObjectId
from fastapi import APIRouter
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.events import _recordings, _routes
from porchlight.events._bucket import ClipBucket
from porchlight.events._clips import Clips
from porchlight.events._events import Events
from porchlight.events._from_doorbell import from_doorbell
from porchlight.events._purge import forget_clips, forget_events
from porchlight.events._retention import EVERY, FIRST_AFTER, sweep_if_ours
from porchlight.events._routes import bucket as clip_bucket
from porchlight.events._routes import made_bucket
from porchlight.shared.resources import Document, Resources

router = APIRouter()
router.include_router(_routes.router)
router.include_router(_recordings.router)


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


async def unread_counts(
    db: AsyncDatabase[Document], marks: Sequence[tuple[ObjectId, datetime]]
) -> dict[ObjectId, int]:
    """Per doorbell, the alerts that came after the person's mark (each
    doorbell with its own mark). Doorbells with none aren't there."""
    return await Events(db).unread(marks)


__all__ = [
    "ClipBucket",
    "clip_bucket",
    "forget_clips",
    "forget_events",
    "from_doorbell",
    "router",
    "start",
    "unread_counts",
]
