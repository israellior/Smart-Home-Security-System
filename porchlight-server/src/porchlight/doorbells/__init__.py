"""Doorbells: the doorbells a person has, and who shares them. Listing,
naming and preferences; claiming with a code; share codes and members;
Wi-Fi; the faces a doorbell knows. Also the doorbell's own calls: its
identity (/self) and its IoT certificate.

Moves from Node one part at a time in step 4. Moved so far:
- since Events (2026-12-25): the two checks of who may touch a doorbell,
  one of its people or the doorbell itself (Node's requireDeviceAccess and
  requireDevice), and who wants to hear about it;
- the faces (module 4, 2026-12-27): the people a doorbell knows, their
  photos, and sending the list to the doorbell (_faces.py);
- Wi-Fi (module 5, 2026-12-28): asking the doorbell what networks it sees,
  and to move to one (_wifi.py). With it, a doorbell's software and presence
  as Updates reads them for Update now;
- the app's main screen (module 6, 2026-12-28): the list with what's new,
  adding, claiming, joining, details and settings, notification settings,
  the seen mark, the share code and the members list (_doorbell_routes.py);
- removing someone, and leaving (module 7, 2026-12-28); and this module's
  part of deleting a doorbell (_purge.py: its people and their photos, its
  memberships and itself, telling it, and retiring its IoT identity:
  _certificates.py). The removals package runs the whole purge;
- the doorbell's own side (module 8, 2026-12-28): its /self
  (_hardware_routes.py) and the issuing of its certificate (_issuing.py,
  whose route is the devicelink package's); and what it says through the
  inbox, which devicelink's reader hands here: whether it is connected
  (_presence.py), its signal, the faces after its hello and its verdict on
  each photo (_faces.py), the networks it sees and how a move goes
  (_wifi.py).
- the factory (2026-12-30, when Node's server went): minting a doorbell's
  identity and claim code (_minting.py), for the `porchlight mint` command
  (porchlight/factory.py), Node's scripts/mint-device.mjs.

Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from bson import ObjectId
from fastapi import APIRouter, FastAPI
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.doorbells import _doorbell_routes, _face_routes, _faces, _hardware_routes, _wifi
from porchlight.doorbells._access import CallingDoorbell, DoorbellInPath, Member, MemberOf, OwnerOf
from porchlight.doorbells._certificates import Identities, identities
from porchlight.doorbells._codes import usable_key
from porchlight.doorbells._doorbell_routes import UnreadCounts
from porchlight.doorbells._doorbells import (
    SOFTWARE_FIELDS,
    Doorbell,
    Doorbells,
    Memberships,
    Software,
    software_of,
)
from porchlight.doorbells._face_routes import PHOTO_PATH, made_photos
from porchlight.doorbells._face_routes import photos as photo_bucket
from porchlight.doorbells._faces import MAX_PHOTO_BYTES
from porchlight.doorbells._issuing import CertificateRefused, Issued, issue_certificate
from porchlight.doorbells._minting import Factory, Minted, MintRefused, device_id_of, is_device_id
from porchlight.doorbells._people import People
from porchlight.doorbells._photos import PhotoBucket
from porchlight.doorbells._presence import Presence, apply_presence, forget_link, link_of, link_reading
from porchlight.doorbells._purge import (
    forget_doorbell,
    forget_faces,
    leave_everything,
    owned_by,
    retire_identity,
    tell_removed,
)
from porchlight.shared.resources import Document, Resources

LARGER_BODIES = {PHOTO_PATH: MAX_PHOTO_BYTES}
"""Routes that take more than the usual 100 KB body: a face's photo, 200 KiB."""

router = APIRouter()
router.include_router(_doorbell_routes.router)
router.include_router(_face_routes.router)
router.include_router(_wifi.router)
router.include_router(_hardware_routes.router)


def use_unread_counts(app: FastAPI, counter: UnreadCounts) -> None:
    """How the doorbell list counts what's new on each doorbell: Events'
    counter, handed over by api.py (this module can't import Events)."""
    app.state.unread_counts = counter


async def start(r: Resources) -> None:
    """Run once when the api starts: the indexes, as Node makes them, and the
    photos' bucket client, so no request waits for it to be made."""
    await Doorbells(r.db).prepare()
    await Memberships(r.db).prepare()
    await People(r.db).prepare()
    made_photos(r)


def claim_key(r: Resources) -> str | None:
    """The key claim codes are hashed with, if it's long enough to use."""
    pepper = r.settings.claim_code_pepper
    return usable_key(pepper.get_secret_value() if pepper else None)


def factory(r: Resources, *, key: str) -> Factory:
    """The factory's side of the doorbells, for the `porchlight mint` command."""
    return Factory(r.db, identities(r), key=key)


async def people_wanting(
    db: AsyncDatabase[Document], doorbell_id: ObjectId, preference: str
) -> list[ObjectId]:
    """The people on a doorbell with a notification preference on (notifRing, notifMotion)."""
    return await Memberships(db).wanting(doorbell_id, preference)


async def software(db: AsyncDatabase[Document], doorbell_id: ObjectId) -> Software | None:
    """A doorbell's software and presence, read fresh; None if it's gone."""
    return await Doorbells(db).software(doorbell_id)


async def with_device_id(db: AsyncDatabase[Document], device_id: str) -> Doorbell | None:
    """The doorbell with this name on the hardware; None for anything else."""
    return await Doorbells(db).with_device_id(device_id)


async def role_of(db: AsyncDatabase[Document], doorbell_id: ObjectId, user_id: ObjectId) -> str | None:
    """Whether someone belongs to a doorbell: "owner" or "member", or None."""
    return await Memberships(db).role(doorbell_id, user_id)


async def document(db: AsyncDatabase[Document], doorbell_id: ObjectId) -> Document | None:
    """A doorbell's whole document, as stored (for issuing its certificate)."""
    return await Doorbells(db).document(doorbell_id)


async def video_made(db: AsyncDatabase[Document], doorbell_id: ObjectId, video: Mapping[str, str]) -> None:
    """Notes its KVS channel and stream, once Live view has made them."""
    await Doorbells(db).video_made(doorbell_id, video)


async def video_gone(db: AsyncDatabase[Document], doorbell_id: ObjectId) -> None:
    """Forgets its KVS channel, which turned out to be gone."""
    await Doorbells(db).video_gone(doorbell_id)


async def faces_hello(
    r: Resources, doorbell: Doorbell, frame: Mapping[str, Any], received_at: datetime
) -> None:
    """What its hello says about faces; sends the list if it's behind."""
    await _faces.hello(r, doorbell, frame, received_at, made_photos(r))


async def faces_verdicts(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """Its verdict on each photo of a list, and which list it applied."""
    await _faces.verdicts(r, doorbell, frame)


async def wifi_networks(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """The networks it sees, to the screens."""
    await _wifi.networks(r, doorbell, frame)


async def wifi_move_status(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """How a move to another network is going, to the screens."""
    await _wifi.move_status(r, doorbell, frame)


__all__ = [
    "LARGER_BODIES",
    "SOFTWARE_FIELDS",
    "CallingDoorbell",
    "CertificateRefused",
    "Doorbell",
    "DoorbellInPath",
    "Factory",
    "Identities",
    "Issued",
    "Member",
    "MemberOf",
    "MintRefused",
    "Minted",
    "OwnerOf",
    "PhotoBucket",
    "Presence",
    "Software",
    "UnreadCounts",
    "apply_presence",
    "claim_key",
    "device_id_of",
    "document",
    "faces_hello",
    "faces_verdicts",
    "factory",
    "forget_doorbell",
    "forget_faces",
    "forget_link",
    "identities",
    "is_device_id",
    "issue_certificate",
    "leave_everything",
    "link_of",
    "link_reading",
    "owned_by",
    "people_wanting",
    "photo_bucket",
    "retire_identity",
    "role_of",
    "router",
    "software",
    "software_of",
    "start",
    "tell_removed",
    "use_unread_counts",
    "video_gone",
    "video_made",
    "wifi_move_status",
    "wifi_networks",
    "with_device_id",
]
