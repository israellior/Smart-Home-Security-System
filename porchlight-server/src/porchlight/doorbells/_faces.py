"""The people a doorbell knows by face: Node's services/faces.js, this
server's side of "Faces" in the device repo's docs/server-brief.md.

The doorbell decides who is at the door, on its own, from codes it makes
itself. This side keeps the list, the photos and the names, and makes sure
the doorbell has the current list:

- Every change to the photos raises Device.facesRevision and sends the
  whole list to the doorbell if it's online: whole, never a change to it, so
  leaving someone out is how they're deleted, and a list that got lost is
  repaired by the next one.
- Every hello reports the revision the doorbell last applied, and one
  behind is sent the list again. (Node answers the hello, and stores the
  doorbell's verdict on each photo, until the doorbells' messages move.
  Both build the list the same way, from the same documents.)
"""

import base64
import logging
import re
import secrets
from typing import cast

from bson import ObjectId

from porchlight.doorbells._doorbells import Doorbells, FacesState
from porchlight.doorbells._people import People
from porchlight.doorbells._photos import PhotoBucket, face_key
from porchlight.shared.database import js_single_spaced
from porchlight.shared.resources import Resources

log = logging.getLogger(__name__)

MAX_PEOPLE = 10
MAX_PHOTOS = 20
MAX_PHOTO_BYTES = 200 * 1024
MAX_NAME = 60

PERMANENT = frozenset({"no face", "more than one face", "face too small", "not a picture"})
"""Failures that would fail the same way next time: such a photo isn't sent
again, and only a new one helps. A download that failed may work tomorrow."""

_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


def new_id(prefix: str) -> str:
    """ "p_" or "f_" and nine random characters, as Node makes them: random,
    so an id says nothing about how many people a doorbell knows or in what
    order; short, because the doorbell logs them."""
    return f"{prefix}_{base64.urlsafe_b64encode(secrets.token_bytes(7)).decode()[:9]}"


def is_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def clean_name(value: object) -> str:
    """A name as Node keeps one: trimmed, its spaces single; "" for anything not text."""
    return js_single_spaced(value) if isinstance(value, str) else ""


async def sync_frame(
    people: People, photos: PhotoBucket, device: ObjectId, state: FacesState
) -> dict[str, object]:
    """The list the brief describes: everyone, and a link per photo, leaving
    out the photos the doorbell could never use."""
    listed: list[dict[str, object]] = []
    for person in await people.all(device):
        links: list[dict[str, str]] = []
        for photo in person.photos:
            if photo.state == "failed" and photo.error in PERMANENT:
                continue
            url = await photos.link(
                face_key(state.device_id or "undefined", person.person_id, photo.photo_id)
            )
            links.append({"id": photo.photo_id, "url": url})
        listed.append({"id": person.person_id, "photos": links})
    return {"type": "faces-sync", "revision": state.revision, "people": listed}


async def send_faces(r: Resources, device: ObjectId, state: FacesState, photos: PhotoBucket | None) -> bool:
    """Sends the current list to the doorbell, if it's online and can use it.
    Whether it went. An offline doorbell is owed nothing: its next hello
    reports an old revision and gets the list then."""
    if state.reported is None or photos is None or not state.device_id or not state.online:
        return False
    frame = await sync_frame(People(r.db), photos, device, state)
    delivery = await r.link.send(state.device_id, frame, online=True)
    if delivery.sent:
        people = cast(list[dict[str, list[object]]], frame["people"])
        count = sum(len(person["photos"]) for person in people)
        log.info(
            "Faces: list %s sent to %s - %d people, %d photos",
            state.revision,
            state.device_id,
            len(people),
            count,
        )
    return delivery.sent


async def faces_changed(r: Resources, device: ObjectId, photos: PhotoBucket | None) -> None:
    """The list changed: raise the revision, tell anyone with the doorbell
    open, and send it. Called after the change is stored, so a doorbell that
    asks in between is sent the new list, never a half-made one."""
    state = await Doorbells(r.db).faces_changed(device)
    if state is None:
        return
    await r.news.tell(device, {"type": "faces-changed", "revision": state.revision})
    await send_faces(r, device, state, photos)
