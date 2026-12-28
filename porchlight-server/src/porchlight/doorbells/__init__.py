"""Doorbells: the doorbells a person has, and who shares them. Listing,
naming and preferences; claiming with a code; share codes and members;
Wi-Fi; the faces a doorbell knows. Also the doorbell's own calls: its
identity (/self) and its IoT certificate.

Moves from Node one part at a time in step 4. Moved so far:
- since Events (2026-12-25): the two checks of who may touch a doorbell,
  one of its people or the doorbell itself (Node's requireDeviceAccess and
  requireDevice), and who wants to hear about it;
- the faces (module 4, 2026-12-27): the people a doorbell knows, their
  photos, and sending the list to the doorbell (_faces.py). The doorbell's
  side (the list sent after its hello, its verdict on each photo) stays in
  Node's inbox reader until the doorbells' messages move;
- Wi-Fi (module 5, 2026-12-28): asking the doorbell what networks it sees,
  and to move to one (_wifi.py). What it answers stays in Node's inbox
  reader, as for the faces. With it, a doorbell's software and presence
  as Updates reads them for Update now.

Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from bson import ObjectId
from fastapi import APIRouter
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.doorbells import _face_routes, _wifi
from porchlight.doorbells._access import CallingDoorbell, Member, MemberOf, OwnerOf
from porchlight.doorbells._doorbells import (
    SOFTWARE_FIELDS,
    Doorbell,
    Doorbells,
    Memberships,
    Software,
    software_of,
)
from porchlight.doorbells._face_routes import PHOTO_PATH, made_photos
from porchlight.doorbells._faces import MAX_PHOTO_BYTES
from porchlight.doorbells._people import People
from porchlight.shared.resources import Document, Resources

LARGER_BODIES = {PHOTO_PATH: MAX_PHOTO_BYTES}
"""Routes that take more than the usual 100 KB body: a face's photo, 200 KiB."""

router = APIRouter()
router.include_router(_face_routes.router)
router.include_router(_wifi.router)


async def start(r: Resources) -> None:
    """Run once when the api starts: the people's index, as Node makes it, and
    the photos' bucket client, so no request waits for it to be made."""
    await People(r.db).prepare()
    made_photos(r)


async def people_wanting(
    db: AsyncDatabase[Document], doorbell_id: ObjectId, preference: str
) -> list[ObjectId]:
    """The people on a doorbell with a notification preference on (notifRing, notifMotion)."""
    return await Memberships(db).wanting(doorbell_id, preference)


async def software(db: AsyncDatabase[Document], doorbell_id: ObjectId) -> Software | None:
    """A doorbell's software and presence, read fresh; None if it's gone."""
    return await Doorbells(db).software(doorbell_id)


__all__ = [
    "LARGER_BODIES",
    "SOFTWARE_FIELDS",
    "CallingDoorbell",
    "Doorbell",
    "Member",
    "MemberOf",
    "OwnerOf",
    "Software",
    "people_wanting",
    "router",
    "software",
    "software_of",
    "start",
]
