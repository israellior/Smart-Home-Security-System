"""The hourly clean-up: what nobody saved goes a week after it arrived, the
row, its clip in the bucket and the clip's record (Node's
services/events/retention.js).

Ours rather than a bucket lifecycle rule or a TTL index, because neither
sees the other: a lifecycle rule would delete saved clips too, and a TTL
index would leave the videos in the bucket forever.

Every copy of the api has the timer; one each hour does the work, under a
lease in Redis. Two sweeps at once would be harmless (both delete the same
rows), so the lease saves work rather than making anything safe. Node ran
its own until 2026-12-27; this is the only one now.
"""

import logging
from collections import defaultdict
from datetime import datetime, timedelta

from bson import ObjectId

from porchlight.events._bucket import ClipBucket
from porchlight.events._clips import Clips
from porchlight.events._events import Events, retention_cutoff
from porchlight.shared.database import now
from porchlight.shared.resources import Resources

log = logging.getLogger(__name__)

EVERY = timedelta(hours=1)
FIRST_AFTER = timedelta(minutes=2)
"""After start-up rather than during it: a deploy takes the doorbells' calls
back first, and a sweep an hour late deletes nothing it shouldn't."""
LEASE = timedelta(minutes=55)
"""A little under the hour, so the next hour's sweep finds it free."""
BATCH = 500


async def sweep_if_ours(r: Resources, bucket: ClipBucket | None) -> None:
    """The timer's job: the sweep, if no other copy is doing this hour's."""
    if not await r.leases.claim("retention-sweep", lasting=LEASE):
        return
    await sweep(r, bucket, at=now())


async def sweep(r: Resources, bucket: ClipBucket | None, *, at: datetime) -> int:
    """Deletes everything due at `at`. How many rows it removed."""
    cutoff = retention_cutoff(at)
    removed = 0
    # Batches until one comes back short. Rows saved mid-sweep don't loop
    # forever: they're no longer unsaved, so the next batch doesn't find them.
    while True:
        count = await _sweep_batch(r, bucket, cutoff)
        removed += count
        if count < BATCH:
            break
    # Grants never confirmed: their objects are the lifecycle rule's (pending/
    # goes after a day), their records ours.
    stale = await Clips(r.db).delete_stale_pending(cutoff)
    if removed or stale:
        log.info(
            "Retention: removed %d event(s) older than a week, and %d unconfirmed upload record(s)",
            removed,
            stale,
        )
    return removed


async def _sweep_batch(r: Resources, bucket: ClipBucket | None, cutoff: datetime) -> int:
    """THE ORDER IS THE POINT. Rows first, guarded by savedAt: null in the
    delete itself; then objects only for the rows actually deleted. Someone
    can press Save between finding a row and deleting it: the guard keeps
    the row, and asking which survived keeps its video. The other way round
    would delete a just-saved clip's file and keep a row that plays nothing."""
    events, clips = Events(r.db), Clips(r.db)
    expired = await events.expired(cutoff, batch=BATCH)
    if not expired:
        return 0
    deleted = await events.delete_unsaved([event["_id"] for event in expired])

    # By doorbell: an object's key needs the doorbell's name, and an eventId
    # is unique per doorbell, not everywhere.
    by_doorbell: dict[ObjectId, list[str]] = defaultdict(list)
    for event in expired:
        if event["_id"] in deleted:
            by_doorbell[event["device"]].append(event["eventId"])
    names = await _device_ids(r, list(by_doorbell))
    for doorbell, event_ids in by_doorbell.items():
        with_clips = await clips.of_events(doorbell, event_ids)
        if not with_clips:
            continue
        name = names.get(doorbell)
        if bucket is not None and name:
            failed = await bucket.delete(name, with_clips)
            if failed:
                log.error("Retention: %d object delete(s) failed for %s; left in the bucket", failed, name)
        await clips.delete(doorbell, with_clips)
    return len(deleted)


async def _device_ids(r: Resources, doorbells: list[ObjectId]) -> dict[ObjectId, str]:
    found = r.db["devices"].find({"_id": {"$in": doorbells}}, {"deviceId": 1})
    return {device["_id"]: device["deviceId"] async for device in found if device.get("deviceId")}
