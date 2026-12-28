"""Doorbells' part of deleting a doorbell (Node's purgeDevice): the people it
knew and their photos, its memberships and itself, telling it, and its
identity at IoT Core. The removals package runs the whole purge in Node's
order, with Events' part between the people and the memberships; each part
here only forgets what this module holds.

The bucket and IoT Core are best-effort, as in Node: one that can't be
reached is logged and the delete goes on, since someone deleting their
doorbell must not be stopped by AWS.
"""

import logging

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.doorbells._certificates import Identities
from porchlight.doorbells._doorbells import Doorbell, Doorbells, Memberships
from porchlight.doorbells._people import People
from porchlight.doorbells._photos import PhotoBucket, face_key
from porchlight.shared.doorbell_link import DoorbellLink
from porchlight.shared.resources import Document

log = logging.getLogger(__name__)

DELETED = "This doorbell was deleted"
"""What the doorbell is told, as Node tells it."""


async def forget_faces(db: AsyncDatabase[Document], photos: PhotoBucket | None, doorbell: Doorbell) -> None:
    """The people it knew, and their faces: the photos first, then the rows
    that know where they are (once those are gone, nothing does)."""
    people = People(db)
    known = await people.all(doorbell.id)
    if photos is not None and doorbell.device_id and known:
        keys = [
            face_key(doorbell.device_id, p.person_id, photo.photo_id) for p in known for photo in p.photos
        ]
        try:
            failed = await photos.delete(keys)
        except Exception as error:  # best-effort: see the module's docstring
            log.error("Could not remove face photos for %s: %s", doorbell.device_id, error)
        else:
            if failed:
                log.error(
                    "Could not remove face photos for %s: %d of %d not deleted",
                    doorbell.device_id,
                    failed,
                    len(keys),
                )
    await people.delete_all(doorbell.id)


async def forget_doorbell(db: AsyncDatabase[Document], doorbell_id: ObjectId) -> None:
    """Everyone's membership, then the doorbell itself."""
    await Memberships(db).remove_doorbell(doorbell_id)
    await Doorbells(db).delete(doorbell_id)


async def tell_removed(link: DoorbellLink, doorbell: Doorbell) -> None:
    """`removed`, only now that the record is gone: told first, it could
    reconnect and register again against a doorbell half deleted. It's held
    for a doorbell that is away, and its bridge turns it into the fault
    pattern."""
    await link.send(doorbell.device_id, {"type": "removed", "reason": DELETED}, online=True)


async def retire_identity(identities: Identities, doorbell: Doorbell) -> None:
    """Its certificates stop working and its thing goes, after it has been
    told. A doorbell that missed `removed` finds out at its next connect."""
    if not doorbell.device_id:
        return
    try:
        await identities.retire_all(doorbell.device_id)
    except Exception as error:  # best-effort: see the module's docstring
        log.error("Could not retire %s's IoT certificate: %s", doorbell.device_id, error)


async def owned_by(db: AsyncDatabase[Document], user_id: ObjectId) -> list[Doorbell]:
    """The doorbells this person owns (deleting the account deletes them)."""
    return await Doorbells(db).several(await Memberships(db).owned_by(user_id))


async def leave_everything(db: AsyncDatabase[Document], user_id: ObjectId) -> None:
    """This person, from every doorbell they're still on."""
    await Memberships(db).remove_person(user_id)
