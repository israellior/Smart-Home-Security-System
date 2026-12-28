"""Deleting a doorbell and everything that belongs to it, for everyone:
Node's purgeDevice, in its order. One purge for "Delete this doorbell" and
for deleting an account (which deletes every doorbell it owns), so the two
can never disagree about what "deleted" leaves behind.
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from pymongo.asynchronous.database import AsyncDatabase

from porchlight import doorbells, events, liveview
from porchlight.shared.doorbell_link import DoorbellLink
from porchlight.shared.redis import ForgetDoorbell, Orders
from porchlight.shared.resources import Document, Resources, resources


@dataclass(frozen=True)
class Purge:
    """What a purge reaches: the database, the two buckets, the link to the
    doorbells, the orders for Node, IoT Core's control plane and KVS. A
    Facade (GoF) for the routes, which see one call."""

    db: AsyncDatabase[Document]
    clips: events.ClipBucket | None
    photos: doorbells.PhotoBucket | None
    link: DoorbellLink
    orders: Orders
    identities: doorbells.Identities
    video: liveview.Video

    async def doorbell(self, doorbell: doorbells.Doorbell) -> None:
        # Recordings first, then the faces: the two with a privacy cost, each
        # with its objects before the rows that know where they are.
        await events.forget_clips(self.db, self.clips, doorbell.id, doorbell.device_id)
        await doorbells.forget_faces(self.db, self.photos, doorbell)
        # Mongo cascades nothing. Events before memberships and the doorbell.
        await events.forget_events(self.db, doorbell.id)
        await doorbells.forget_doorbell(self.db, doorbell.id)
        # Only now that the record is gone: the doorbell, then what Node
        # holds for it (its live calls, its signal strength), then its
        # identity at IoT Core and its KVS channel and stream.
        await doorbells.tell_removed(self.link, doorbell)
        await self.orders.give(ForgetDoorbell(doorbell=doorbell.id))
        await doorbells.retire_identity(self.identities, doorbell)
        await liveview.forget_video(self.video, doorbell.device_id)


def purge(
    r: Annotated[Resources, Depends(resources)],
    clips: Annotated[events.ClipBucket | None, Depends(events.clip_bucket)],
    photos: Annotated[doorbells.PhotoBucket | None, Depends(doorbells.photo_bucket)],
    identities: Annotated[doorbells.Identities, Depends(doorbells.identities)],
    video: Annotated[liveview.Video, Depends(liveview.video)],
) -> Purge:
    """For a route: a purge with this app's parts (each module's own
    dependency, so a test that swaps one swaps it here too)."""
    return Purge(
        db=r.db, clips=clips, photos=photos, link=r.link, orders=r.orders, identities=identities, video=video
    )


ThePurge = Annotated[Purge, Depends(purge)]
