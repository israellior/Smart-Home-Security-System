"""Events' part of deleting a doorbell (Node's purgeDevice): its recordings,
first of everything, and its events. The removals package runs the whole
purge in Node's order.

Recordings first, and the bucket before the rows that point at it: a
deleted doorbell leaving its video behind is the one failure here with a
privacy cost, and once the clip rows are gone nothing knows the objects
exist. Best-effort, as in Node: an unreachable bucket is logged, and the
delete goes on.
"""

import logging

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.events._bucket import ClipBucket
from porchlight.events._clips import Clips
from porchlight.events._events import Events
from porchlight.shared.resources import Document

log = logging.getLogger(__name__)


async def forget_clips(
    db: AsyncDatabase[Document], bucket: ClipBucket | None, doorbell_id: ObjectId, device_id: str | None
) -> None:
    """Its clips: the objects, then the rows."""
    clips = Clips(db)
    if bucket is not None and device_id:
        event_ids = await clips.all_of(doorbell_id)
        if event_ids:
            try:
                failed = await bucket.delete(device_id, event_ids)
            except Exception as error:  # best-effort: see the module's docstring
                log.error("Could not remove clips for %s: %s", device_id, error)
            else:
                if failed:
                    log.error("Could not remove clips for %s: %d objects not deleted", device_id, failed)
    await clips.delete_all(doorbell_id)


async def forget_events(db: AsyncDatabase[Document], doorbell_id: ObjectId) -> None:
    """Its events, before its memberships and itself: if the purge dies
    halfway, a doorbell with no events is a better failure than events
    pointing at nothing."""
    await Events(db).delete_all(doorbell_id)
