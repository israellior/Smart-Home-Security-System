"""The faces' routes, with Node's answers word for word (controllers/
faceController.js):

    GET    /api/devices/{device}/faces                           who's known; does the doorbell have the list
    POST   /api/devices/{device}/faces                           someone new, by name
    PATCH  /api/devices/{device}/faces/{person}                  a new name
    DELETE /api/devices/{device}/faces/{person}                  forgotten, photos and all
    POST   /api/devices/{device}/faces/{person}/photos           a photo, as the raw JPEG body
    DELETE /api/devices/{device}/faces/{person}/photos/{photo}   one photo gone
    GET    /api/devices/{device}/faces/{person}/photos/{photo}   a link to see it

Any member sees who is saved. Only the owner adds, renames or removes
anyone: a face is the most personal thing this app holds, and saving one
changes what every member's notifications say about a person.

Choices made differently from Node: a photo over 200 KiB is 413 (Node's
body limit error reaches its catch-all, a 500); the 20th photo's place is
taken in the write itself, so two uploads at once can't both get it.
"""

import logging
from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response

from porchlight.doorbells._access import Member, MemberOf, OwnerOf
from porchlight.doorbells._doorbells import Doorbells
from porchlight.doorbells._faces import (
    MAX_NAME,
    MAX_PEOPLE,
    MAX_PHOTO_BYTES,
    MAX_PHOTOS,
    clean_name,
    faces_changed,
    is_id,
    new_id,
)
from porchlight.doorbells._people import People, Person, Photo, view
from porchlight.doorbells._photos import PhotoBucket, face_key, s3_photo_bucket
from porchlight.shared.database import js_length, now
from porchlight.shared.resources import Resources, resources

log = logging.getLogger(__name__)

NO_STORAGE = "Photo storage is not set up on this server."
NO_PERSON = "Person not found"
NO_PHOTO = "Photo not found"
BAD_NAME = f"A name of 1 to {MAX_NAME} characters"
TOO_MANY_PEOPLE = f"A doorbell can know at most {MAX_PEOPLE} people."
TOO_MANY_PHOTOS = f"At most {MAX_PHOTOS} photos of one person."
NOT_A_PHOTO = "Send the photo as image/jpeg"
NOT_A_JPEG = "That is not a JPEG"

JPEG_START = b"\xff\xd8\xff"
"""JPEG's own first three bytes. Anything else would only come back from the
doorbell as "not a picture", after a round trip."""

PHOTO_PATH = r"/api/devices/[^/]+/faces/[^/]+/photos"
"""The one route that takes more than the usual body (http.py's larger_bodies)."""

router = APIRouter()

JsonBody = Annotated[Any, Body()]
TheResources = Annotated[Resources, Depends(resources)]


def _s3_photo_bucket(r: Resources) -> PhotoBucket | None:
    return s3_photo_bucket(r.settings)


def made_photos(r: Resources) -> PhotoBucket | None:
    """The bucket's photos, made once per app (per_app keys on the function,
    so it must be the same one each time); None without a bucket."""
    return r.per_app(_s3_photo_bucket)


async def photos(r: TheResources) -> PhotoBucket | None:
    """For a route; the client itself is made when the api starts."""
    return made_photos(r)


ThePhotos = Annotated[PhotoBucket | None, Depends(photos)]


def _fields(body: object) -> dict[str, Any]:
    """The JSON body's fields; {} for anything but an object, as Express gives."""
    return cast(dict[str, Any], body) if isinstance(body, dict) else {}


def _faces_of(member: Member) -> str:
    """The doorbell's name in the bucket, as Node's `${deviceId}` writes a missing one."""
    return member.doorbell.device_id or "undefined"


async def _person(r: Resources, member: Member, person_id: str) -> Person:
    if not is_id(person_id):
        raise HTTPException(status_code=404, detail=NO_PERSON)
    person = await People(r.db).find(member.doorbell.id, person_id)
    if person is None:
        raise HTTPException(status_code=404, detail=NO_PERSON)
    return person


def _has_photo(person: Person, photo_id: str) -> bool:
    return is_id(photo_id) and any(photo.photo_id == photo_id for photo in person.photos)


def _name(body: object) -> str:
    name = clean_name(_fields(body).get("name"))
    if not name or js_length(name) > MAX_NAME:
        raise HTTPException(status_code=400, detail=BAD_NAME)
    return name


@router.get("/api/devices/{device}/faces")
async def list_people(member: MemberOf, r: TheResources) -> dict[str, object]:
    """Everyone this doorbell knows, and whether the doorbell has the latest
    list: `applied` false is a doorbell that's offline or still coding photos."""
    people = await People(r.db).all(member.doorbell.id)
    state = await Doorbells(r.db).faces_state(member.doorbell.id)
    return {
        "people": [view(person) for person in people],
        "revision": state.revision if state else 0,
        "doorbell": {
            "canRecognise": state is not None and state.reported is not None,
            "applied": state is not None and state.applied,
        },
        "limits": {"people": MAX_PEOPLE, "photos": MAX_PHOTOS, "photoBytes": MAX_PHOTO_BYTES},
    }


@router.post("/api/devices/{device}/faces", status_code=201)
async def create_person(member: OwnerOf, r: TheResources, body: JsonBody = None) -> dict[str, object]:
    name = _name(body)
    people = People(r.db)
    if await people.count(member.doorbell.id) >= MAX_PEOPLE:
        raise HTTPException(status_code=409, detail=TOO_MANY_PEOPLE)
    person = await people.create(
        member.doorbell.id, person_id=new_id("p"), name=name, added_by=member.user_id
    )
    # No photos yet, so nothing for the doorbell to learn: the list changes
    # when the first photo is added.
    return {"person": view(person)}


@router.patch("/api/devices/{device}/faces/{person_id}")
async def rename_person(
    member: OwnerOf, person_id: str, r: TheResources, body: JsonBody = None
) -> dict[str, object]:
    person = await _person(r, member, person_id)
    name = _name(body)
    # The doorbell never knew the name, so it isn't sent anything.
    return {"person": view(await People(r.db).rename(person, name))}


@router.delete("/api/devices/{device}/faces/{person_id}", status_code=204)
async def delete_person(member: OwnerOf, person_id: str, r: TheResources, bucket: ThePhotos) -> Response:
    person = await _person(r, member, person_id)
    keys = [face_key(_faces_of(member), person.person_id, photo.photo_id) for photo in person.photos]
    await People(r.db).delete(person)
    # The record first: a doorbell asking in between is sent a list without
    # them. A photo the bucket fails to delete is only clutter once nothing
    # points at it, and is logged so it can be found.
    if bucket is not None and keys:
        try:
            failed = await bucket.delete(keys)
        except Exception:  # counted as all failed, as Node's .catch does
            failed = len(keys)
        if failed:
            log.error("Faces: %d photo(s) of a deleted person left in the bucket", failed)
    await faces_changed(r, member.doorbell.id, bucket)
    return Response(status_code=204)


@router.post("/api/devices/{device}/faces/{person_id}/photos", status_code=201)
async def add_photo(
    member: OwnerOf, person_id: str, r: TheResources, bucket: ThePhotos, request: Request
) -> dict[str, object]:
    """One photo, as the body (Content-Type: image/jpeg, at most 200 KiB): a
    cropped face from the app's scan. The doorbell finds the face in it again
    itself, so the crop doesn't have to be exact."""
    if bucket is None or not member.doorbell.device_id:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    person = await _person(r, member, person_id)

    # Express's raw parser reads only a body of this type; any other is no photo.
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    photo = await request.body() if media_type == "image/jpeg" else b""
    if not photo:
        raise HTTPException(status_code=400, detail=NOT_A_PHOTO)
    if not photo.startswith(JPEG_START):
        raise HTTPException(status_code=400, detail=NOT_A_JPEG)
    if len(person.photos) >= MAX_PHOTOS:
        raise HTTPException(status_code=409, detail=TOO_MANY_PHOTOS)

    photo_id = new_id("f")
    key = face_key(member.doorbell.device_id, person.person_id, photo_id)
    await bucket.put(key, photo)
    added = await People(r.db).add_photo(
        person,
        Photo(photo_id=photo_id, bytes=len(photo), state="pending", error=None, added_at=now()),
        at_most=MAX_PHOTOS,
    )
    if added is None:
        # Another upload took the last place, or they were deleted meanwhile.
        try:
            await bucket.delete([key])
        except Exception as error:  # clutter at worst; logged
            log.warning("Faces: a refused photo stayed in the bucket (%s): %s", key, error)
        if await People(r.db).find(member.doorbell.id, person.person_id) is None:
            raise HTTPException(status_code=404, detail=NO_PERSON)
        raise HTTPException(status_code=409, detail=TOO_MANY_PHOTOS)
    await faces_changed(r, member.doorbell.id, bucket)
    return {"person": view(added)}


@router.delete("/api/devices/{device}/faces/{person_id}/photos/{photo_id}")
async def delete_photo(
    member: OwnerOf, person_id: str, photo_id: str, r: TheResources, bucket: ThePhotos
) -> dict[str, object]:
    person = await _person(r, member, person_id)
    if not _has_photo(person, photo_id):
        raise HTTPException(status_code=404, detail=NO_PHOTO)
    changed = await People(r.db).remove_photo(person, photo_id)
    if changed is None:
        raise HTTPException(status_code=404, detail=NO_PHOTO)
    if bucket is not None:
        try:
            await bucket.delete([face_key(_faces_of(member), person.person_id, photo_id)])
        except Exception as error:  # clutter at worst, as in Node
            log.warning("Faces: a deleted photo stayed in the bucket: %s", error)
    await faces_changed(r, member.doorbell.id, bucket)
    return {"person": view(changed)}


@router.get("/api/devices/{device}/faces/{person_id}/photos/{photo_id}")
async def photo_link(
    member: MemberOf, person_id: str, photo_id: str, r: TheResources, bucket: ThePhotos
) -> dict[str, object]:
    """A short-lived link to one saved photo, for the app to show it."""
    if bucket is None or not member.doorbell.device_id:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    person = await _person(r, member, person_id)
    if not _has_photo(person, photo_id):
        raise HTTPException(status_code=404, detail=NO_PHOTO)
    return {"url": await bucket.link(face_key(member.doorbell.device_id, person.person_id, photo_id))}
