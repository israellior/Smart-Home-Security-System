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
  behind is sent the list again (`hello`, since module 8, from the inbox).
- The doorbell answers per photo, and that becomes each photo's state, which
  the app shows: a photo it couldn't use says why (`verdicts`).
"""

import base64
import dataclasses
import logging
import re
import secrets
from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from bson import ObjectId

from porchlight.doorbells._doorbells import Doorbell, Doorbells, FacesState
from porchlight.doorbells._people import People, Verdict
from porchlight.doorbells._photos import PhotoBucket, face_key
from porchlight.shared.database import MISSING, js_integer, js_single_spaced, js_slice, js_string
from porchlight.shared.resources import Document, Resources

log = logging.getLogger(__name__)

MAX_PEOPLE = 10
MAX_PHOTOS = 20
MAX_PHOTO_BYTES = 200 * 1024
MAX_NAME = 60

PERMANENT = frozenset({"no face", "more than one face", "face too small", "not a picture"})
"""Failures that would fail the same way next time: such a photo isn't sent
again, and only a new one helps. A download that failed may work tomorrow."""

ERRORS = ("no face", "more than one face", "face too small", "could not download", "not a picture")
"""What a doorbell may say about a photo, word for word. Anything else is
stored as the general one, rather than as whatever arrived."""

GENERAL_ERROR = "could not download"

MAX_MODEL = 64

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


async def hello(
    r: Resources,
    doorbell: Doorbell,
    frame: Mapping[str, Any],
    received_at: datetime,
    photos: PhotoBucket | None,
) -> None:
    """A doorbell's hello (Node's onFacesHello): whether it can recognise faces,
    with which model, and which list it has. Behind, or never had one: it is
    sent the list, whatever its stored presence says yet, since it has just
    spoken. Also the way back from a list that arrived incomplete: a doorbell
    missing a part says hello again rather than apply half a list."""
    said = frame.get("faces")
    # JavaScript's `faces && typeof faces === 'object'`: a list counts too.
    reported: Document | None = None
    revision: int | None = None
    if isinstance(said, dict | list):
        fields = cast(dict[str, Any], said) if isinstance(said, dict) else {}
        model = fields.get("model")
        given = fields.get("revision")
        revision = int(given) if js_integer(given) else None
        reported = {
            "model": js_slice(model, MAX_MODEL) if isinstance(model, str) else None,
            "revision": revision,
            "reportedAt": received_at,
        }
    state = await Doorbells(r.db).faces_reported(doorbell.id, reported)
    if state is None or reported is None:
        return
    if revision != state.revision:
        await send_faces(r, doorbell.id, dataclasses.replace(state, online=True), photos)


async def verdicts(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    """The doorbell's answer to a list (Node's handleFacesStatus): per photo,
    usable or why not, stored on the photo, and the revision it applied,
    stored on the doorbell. Matched on the doorbell's own photo ids: a photo
    deleted since matches nothing."""
    given = frame.get("photos")
    photos = cast(list[object], given)[: MAX_PEOPLE * MAX_PHOTOS] if isinstance(given, list) else []
    found: list[Verdict] = []
    usable = 0
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        fields = cast(dict[str, Any], photo)
        ok = fields.get("ok") is True
        usable += ok
        if not is_id(fields.get("id")):
            continue
        error = fields.get("error")
        found.append(
            Verdict(
                photo_id=fields["id"],
                ok=ok,
                error=None
                if ok
                else (error if isinstance(error, str) and error in ERRORS else GENERAL_ERROR),
            )
        )
    await People(r.db).verdicts(doorbell.id, found)

    revision = frame.get("revision", MISSING)
    if js_integer(revision):
        await Doorbells(r.db).faces_applied(doorbell.id, int(revision))
    log.info(
        "Faces: %s applied list %s - %d of %d photos usable",
        doorbell.device_id,
        js_string(revision),
        usable,
        len(photos),
    )
    # As Node sends it: whatever the doorbell said, and no revision at all
    # when it said none (JSON.stringify leaves undefined out).
    changed: dict[str, object] = {"type": "faces-changed"}
    if revision is not MISSING:
        changed["revision"] = revision
    await r.news.tell(doorbell.id, changed)


async def faces_changed(r: Resources, device: ObjectId, photos: PhotoBucket | None) -> None:
    """The list changed: raise the revision, tell anyone with the doorbell
    open, and send it. Called after the change is stored, so a doorbell that
    asks in between is sent the new list, never a half-made one."""
    state = await Doorbells(r.db).faces_changed(device)
    if state is None:
        return
    await r.news.tell(device, {"type": "faces-changed", "revision": state.revision})
    await send_faces(r, device, state, photos)
