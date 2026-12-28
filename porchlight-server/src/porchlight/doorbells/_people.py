"""The people a doorbell knows by face, in `people`.

Kept exactly as Node's model has them (models/Person.js, read on the bench),
because Node writes them too while its inbox reader still reads (module 8's
switch): it stores the doorbell's verdict on each photo. The field order is
Mongoose's: _id, device, personId, name, addedBy, photos, createdAt,
updatedAt, __v; a photo is photoId, bytes, state, error, addedAt, with no
_id of its own.

Mongoose's version key goes up by one at every change to `photos` (a photo
added or taken away), not at a rename, and so it does here.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, cast

from bson import ObjectId
from pymongo import ReturnDocument, UpdateOne
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.shared.database import ensure_index, js_time, now
from porchlight.shared.resources import Document


@dataclass(frozen=True)
class Photo:
    photo_id: str
    bytes: int
    state: str
    """pending (stored; the doorbell hasn't said), ok, or failed."""
    error: str | None
    """The doorbell's own words for a failure."""
    added_at: datetime | None


@dataclass(frozen=True)
class Person:
    id: ObjectId
    person_id: str
    """What the doorbell knows them by: random, short, never from the name."""
    name: str
    photos: tuple[Photo, ...]
    created_at: datetime | None


def _photo(found: Any) -> Photo:
    # Read leniently: Node wrote these, and one odd photo must not hide a person.
    fields = cast(dict[str, Any], found) if isinstance(found, dict) else {}
    size = fields.get("bytes")
    error = fields.get("error")
    added = fields.get("addedAt")
    return Photo(
        photo_id=str(fields.get("photoId", "")),
        bytes=size if isinstance(size, int) and not isinstance(size, bool) else 0,
        state=str(fields.get("state", "pending")),
        error=error if isinstance(error, str) else None,
        added_at=added if isinstance(added, datetime) else None,
    )


def _person(found: Document) -> Person:
    photos = found.get("photos")
    created = found.get("createdAt")
    return Person(
        id=found["_id"],
        person_id=str(found.get("personId", "")),
        name=str(found.get("name", "")),
        photos=tuple(_photo(p) for p in cast(list[Any], photos)) if isinstance(photos, list) else (),
        created_at=created if isinstance(created, datetime) else None,
    )


def view(person: Person) -> dict[str, object]:
    """A person as Node's faceController answers with one."""
    return {
        "id": person.person_id,
        "name": person.name,
        "photos": [
            {
                "id": photo.photo_id,
                "state": photo.state,
                "error": photo.error,
                "addedAt": js_time(photo.added_at) if photo.added_at else None,
            }
            for photo in person.photos
        ],
        "createdAt": js_time(person.created_at) if person.created_at else None,
    }


@dataclass(frozen=True)
class Verdict:
    """What the doorbell said about one photo it was sent."""

    photo_id: str
    ok: bool
    error: str | None


class People:
    """A Repository over `people`: the routes ask for people, and only this
    class knows they are documents."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._people = db["people"]

    async def prepare(self) -> None:
        """Node's index, with Mongoose's name: a person's id is unique on its doorbell."""
        await ensure_index(
            self._people, [("device", 1), ("personId", 1)], name="device_1_personId_1", unique=True
        )

    async def all(self, device: ObjectId) -> list[Person]:
        """In the order they were added (then by _id, so ties come out the same every time)."""
        found = self._people.find({"device": device}).sort([("createdAt", 1), ("_id", 1)])
        return [_person(document) async for document in found]

    async def count(self, device: ObjectId) -> int:
        return await self._people.count_documents({"device": device})

    async def find(self, device: ObjectId, person_id: str) -> Person | None:
        found = await self._people.find_one({"device": device, "personId": person_id})
        return _person(found) if found else None

    async def create(self, device: ObjectId, *, person_id: str, name: str, added_by: ObjectId) -> Person:
        at = now()
        document: Document = {
            "_id": ObjectId(),
            "device": device,
            "personId": person_id,
            "name": name,
            "addedBy": added_by,
            "photos": [],
            "createdAt": at,
            "updatedAt": at,
            "__v": 0,
        }
        await self._people.insert_one(document)
        return _person(document)

    async def rename(self, person: Person, name: str) -> Person:
        """Mongoose saves nothing when nothing changed, updatedAt included."""
        if name == person.name:
            return person
        found = await self._people.find_one_and_update(
            {"_id": person.id},
            {"$set": {"name": name, "updatedAt": now()}},
            return_document=ReturnDocument.AFTER,
        )
        # Deleted in between: answered with the name asked for (Node's save would be a 500).
        return _person(found) if found else replace(person, name=name)

    async def delete(self, person: Person) -> None:
        await self._people.delete_one({"_id": person.id})

    async def delete_all(self, device: ObjectId) -> None:
        """Everyone this doorbell knew (its purge)."""
        await self._people.delete_many({"device": device})

    async def add_photo(self, person: Person, photo: Photo, *, at_most: int) -> Person | None:
        """Adds a photo unless they already have `at_most`, in one write, so
        two uploads at once can't both take the last place. None when refused
        (full, or deleted in between)."""
        at = now()
        found = await self._people.find_one_and_update(
            {"_id": person.id, f"photos.{at_most - 1}": {"$exists": False}},
            {
                "$push": {
                    "photos": {
                        "photoId": photo.photo_id,
                        "bytes": photo.bytes,
                        "state": photo.state,
                        "error": photo.error,
                        "addedAt": photo.added_at or at,
                    }
                },
                "$inc": {"__v": 1},
                "$set": {"updatedAt": at},
            },
            return_document=ReturnDocument.AFTER,
        )
        return _person(found) if found else None

    async def verdicts(self, device: ObjectId, verdicts: list[Verdict]) -> None:
        """Each photo's state as the doorbell found it, in one round trip
        (Node's bulkWrite, unordered; Mongoose's timestamps set updatedAt)."""
        if not verdicts:
            return
        at = now()
        await self._people.bulk_write(
            [
                UpdateOne(
                    {"device": device, "photos.photoId": verdict.photo_id},
                    {
                        "$set": {
                            "photos.$.state": "ok" if verdict.ok else "failed",
                            "photos.$.error": verdict.error,
                            "updatedAt": at,
                        }
                    },
                )
                for verdict in verdicts
            ],
            ordered=False,
        )

    async def remove_photo(self, person: Person, photo_id: str) -> Person | None:
        """Takes one photo away. None when it was already gone."""
        found = await self._people.find_one_and_update(
            {"_id": person.id, "photos.photoId": photo_id},
            {"$pull": {"photos": {"photoId": photo_id}}, "$inc": {"__v": 1}, "$set": {"updatedAt": now()}},
            return_document=ReturnDocument.AFTER,
        )
        return _person(found) if found else None
