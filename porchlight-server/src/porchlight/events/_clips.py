"""Clips, in `clips`: one per event per doorbell, and where its upload is.

    pending   a grant was given; the object may or may not be uploaded yet
    stored    confirmed and checked against the bucket: playable

Kept exactly as Node's model has them (models/Clip.js), because Node's
recordings write them too. A collection of its own, not part of the event,
because asking for a grant carries nothing but the doorbell and the eventId:
a clip may arrive before its alert, or with none at all, and the confirm
makes the event.
"""

from collections.abc import Sequence
from datetime import datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from porchlight.shared.database import ensure_index
from porchlight.shared.resources import Document

DEFAULTS: Document = {
    "status": "pending",
    "bytes": None,
    "durationMs": None,
    "partial": False,
    "recordedBy": None,
    "confirmedAt": None,
}
"""What Mongoose writes into a new clip for each field left unsaid."""


class Clips:
    """A Repository over `clips`."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._clips = db["clips"]

    async def prepare(self) -> None:
        """Node's indexes. One clip per event per doorbell, enforced: a doorbell
        retrying step 1 must not end up with two."""
        await ensure_index(self._clips, [("device", 1)], name="device_1")
        await ensure_index(
            self._clips, [("device", 1), ("eventId", 1)], name="device_1_eventId_1", unique=True
        )

    async def bind(self, device: ObjectId, event_id: str, at: datetime) -> Document:
        """The clip for this event, made pending if there isn't one. Asking
        again finds the same one, so a retried step 1 gets the same object."""
        return await self._upsert(device, event_id, {}, at)

    async def store(self, device: ObjectId, event_id: str, fields: Document, at: datetime) -> Document:
        """Writes the confirmed clip's fields, making the clip if there's none."""
        return await self._upsert(device, event_id, fields, at)

    async def _upsert(self, device: ObjectId, event_id: str, fields: Document, at: datetime) -> Document:
        unsaid = {name: value for name, value in DEFAULTS.items() if name not in fields}
        update: Document = {
            "$setOnInsert": {**unsaid, "createdAt": at, "__v": 0},
            "$set": {**fields, "updatedAt": at},
        }
        where = {"device": device, "eventId": event_id}
        for _ in range(2):
            try:
                found = await self._clips.find_one_and_update(
                    where, update, upsert=True, return_document=ReturnDocument.AFTER
                )
            except DuplicateKeyError:
                # Made at the same moment by another request: update that one.
                continue
            if found is not None:
                return found
        raise RuntimeError(f"Could not write the clip for {event_id}")

    # Recordings from the live view (_recordings.py).

    async def start_recording(
        self, device: ObjectId, event_id: str, *, by: ObjectId, size: int, duration: float, at: datetime
    ) -> None:
        """A recording's clip, pending, with the size and length it was said to
        have (checked at the confirm), as Node's Clip.create writes it."""
        await self._clips.insert_one(
            {
                **DEFAULTS,
                "device": device,
                "eventId": event_id,
                "recordedBy": by,
                "bytes": size,
                "durationMs": duration,
                "createdAt": at,
                "updatedAt": at,
                "__v": 0,
            }
        )

    async def recording(self, device: ObjectId, event_id: str, by: ObjectId) -> Document | None:
        """The recording `by` started under this id; nobody else's."""
        return await self._clips.find_one({"device": device, "eventId": event_id, "recordedBy": by})

    async def recording_stored(self, clip: Document, size: int, at: datetime) -> Document | None:
        """Marks it playable. A confirm again keeps the first confirm's time."""
        return await self._clips.find_one_and_update(
            {"_id": clip["_id"]},
            {
                "$set": {
                    "status": "stored",
                    "bytes": size,
                    "confirmedAt": clip.get("confirmedAt") or at,
                    "updatedAt": at,
                }
            },
            return_document=ReturnDocument.AFTER,
        )

    async def stored(self, device: ObjectId, event_ids: Sequence[str]) -> dict[str, Document]:
        """The playable clips among these events, by eventId. One query for a page."""
        if not event_ids:
            return {}
        found = self._clips.find({"device": device, "eventId": {"$in": list(event_ids)}, "status": "stored"})
        return {clip["eventId"]: clip async for clip in found}

    async def find_stored(self, device: ObjectId, event_id: str) -> Document | None:
        return await self._clips.find_one({"device": device, "eventId": event_id, "status": "stored"})

    # The hourly sweep (retention.py).

    async def of_events(self, device: ObjectId, event_ids: Sequence[str]) -> list[str]:
        """Which of these events have a clip, whatever its state."""
        found = self._clips.find({"device": device, "eventId": {"$in": list(event_ids)}}, {"eventId": 1})
        return [clip["eventId"] async for clip in found]

    async def all_of(self, device: ObjectId) -> list[str]:
        """Every clip this doorbell has, whatever its state (its purge)."""
        found = self._clips.find({"device": device}, {"eventId": 1})
        return [clip["eventId"] async for clip in found if isinstance(clip.get("eventId"), str)]

    async def delete_all(self, device: ObjectId) -> None:
        await self._clips.delete_many({"device": device})

    async def delete(self, device: ObjectId, event_ids: Sequence[str]) -> None:
        await self._clips.delete_many({"device": device, "eventId": {"$in": list(event_ids)}})

    async def delete_stale_pending(self, cutoff: datetime) -> int:
        """Grants given more than a week ago and never confirmed. Their objects
        are the bucket's lifecycle rule's (pending/ goes after a day)."""
        deleted = await self._clips.delete_many({"status": "pending", "createdAt": {"$lt": cutoff}})
        return deleted.deleted_count
