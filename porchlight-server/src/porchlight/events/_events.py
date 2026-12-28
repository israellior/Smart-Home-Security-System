"""Activity's rows, in `events`: one per motion or ring a doorbell saw, and
one per recording made from the live view.

Kept exactly as Node's model has them (models/Event.js), because Node's
inbox reader writes them too until it moves, and Node's recordings and
unread counts read them. The doorbell owns an event's identity: the pair
(device, eventId), never the _id, says "the same doorbell press".

The kind is stored as a rank (kindRank), because the only change it ever
gets is "raise it, never lower it", which is a compare on a number.
"""

import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import OperationFailure

from porchlight.shared.database import DUPLICATE_KEY, ensure_index, js_date, js_json, js_time
from porchlight.shared.resources import Document

KINDS = ("motion", "ring", "live")
"""By rank. `live` (a recording) is last only because appending renumbers
nothing; its rank means nothing."""

RANK = {kind: rank for rank, kind in enumerate(KINDS)}

ALERT_KINDS = ("motion", "ring")
"""What a doorbell can report, and what the upgrade rule is about."""

RETENTION = timedelta(days=7)
"""How long Activity keeps what nobody saved, counted from when it arrived
(receivedAt), so an alert held through an outage still gets its week."""

FILTERS: dict[str, Document] = {
    "ring": {"kindRank": RANK["ring"]},
    "motion": {"kindRank": RANK["motion"]},
    "live": {"kindRank": RANK["live"]},
    "saved": {"savedAt": {"$ne": None}},
}
"""Activity's filters, on the server: "saved" over a page the app already
had would be "saved, among the newest fifty"."""


def retention_cutoff(at: datetime) -> datetime:
    """The oldest receivedAt an unsaved row may have and still be shown."""
    return at - RETENTION


@dataclass(frozen=True)
class Cursor:
    """An exact place in the list's order (at, then _id, both newest first):
    `at` alone would skip or repeat rows sharing a moment."""

    at: datetime
    id: ObjectId


def encode_cursor(event: Document) -> str:
    return base64.urlsafe_b64encode(f"{js_time(event['at'])}|{event['_id']}".encode()).decode().rstrip("=")


def decode_cursor(text: str) -> Cursor | None:
    """None for anything that isn't a cursor this server (or Node) gave."""
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8", errors="replace")
    except ValueError:
        return None
    parts = raw.split("|")
    if len(parts) < 2 or not parts[1]:
        return None
    at = js_date(parts[0])
    # Node would let Mongoose fail on an id that isn't one (a 500); it can
    # only come from a cursor someone made up, so it's the same 400 here.
    if at is None or not ObjectId.is_valid(parts[1]):
        return None
    return Cursor(at=at, id=ObjectId(parts[1]))


def as_json(event: Mapping[str, Any]) -> dict[str, Any]:
    """The row as Node's toJSON gives it: every stored field but __v and
    kindRank, ids and times as text, empty objects left out (so an empty
    `meta` isn't there at all), then `type` and `expiresAt`."""
    shown: dict[str, Any] = {}
    for name, value in event.items():
        if name not in ("__v", "kindRank"):
            kept = _minimized(js_json(value))
            if kept is not _EMPTY:
                shown[name] = kept
    # Fields Mongoose gives their defaults when a row from before them is read.
    shown.setdefault("savedAt", None)
    shown.setdefault("savedBy", None)
    rank = event.get("kindRank")
    if isinstance(rank, int) and 0 <= rank < len(KINDS):
        shown["type"] = KINDS[rank]
    received = event.get("receivedAt")
    shown["expiresAt"] = (
        None if event.get("savedAt") or not isinstance(received, datetime) else js_time(received + RETENTION)
    )
    return shown


_EMPTY = object()


def _minimized(value: object, *, in_list: bool = False) -> object:
    """Mongoose's `minimize` (on by default in toJSON): an object left empty
    goes, at any depth, so {"a": {}} goes too; but one directly in a list
    stays, as [{}]. _EMPTY where it goes."""
    if isinstance(value, dict):
        kept: dict[str, object] = {}
        for key, inner in cast(dict[str, object], value).items():
            inner = _minimized(inner)
            if inner is not _EMPTY:
                kept[key] = inner
        return kept if kept or in_list else _EMPTY
    if isinstance(value, list):
        return [_minimized(item, in_list=True) for item in cast(list[object], value)]
    return value


@dataclass(frozen=True)
class Upserted:
    event: Document
    existed: bool


class Events:
    """A Repository over `events`. When the data moves to PostgreSQL, this
    class is what changes."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._db = db
        self._events = db["events"]

    async def prepare(self) -> None:
        """Node's indexes, with its names and options."""
        events = self._events
        await ensure_index(events, [("device", 1)], name="device_1")
        # The dedupe, and why a doorbell's retries are safe. Partial, as
        # Node's is: rows from before eventIds existed have none.
        await ensure_index(
            events,
            [("device", 1), ("eventId", 1)],
            name="device_1_eventId_1",
            unique=True,
            partialFilterExpression={"eventId": {"$type": "string"}},
        )
        await ensure_index(events, [("device", 1), ("at", -1)], name="device_1_at_-1")
        await ensure_index(events, [("device", 1), ("receivedAt", 1)], name="device_1_receivedAt_1")
        await ensure_index(events, [("savedAt", 1), ("receivedAt", 1)], name="savedAt_1_receivedAt_1")

    async def upsert(
        self,
        *,
        device: ObjectId,
        event_id: str,
        rank: int,
        at: datetime,
        meta: Document,
        received_at: datetime,
    ) -> Upserted:
        """Records an alert, or finds the one already recorded. Keeps the
        earliest sensor time whichever arrives first, and never raises the
        kind: that is upgrade's, as a compare-and-set.

        findAndModify itself rather than find_one_and_update, for the one
        thing the latter hides: whether the row was already there."""
        try:
            answer = await self._db.command(
                "findAndModify",
                "events",
                query={"device": device, "eventId": event_id},
                update={
                    "$setOnInsert": {
                        "kindRank": rank,
                        "receivedAt": received_at,
                        "meta": meta,
                        "savedAt": None,
                        "savedBy": None,
                        "createdAt": received_at,
                        "__v": 0,
                    },
                    "$min": {"at": at},
                    "$set": {"updatedAt": received_at},
                },
                upsert=True,
                new=True,
                codec_options=self._db.codec_options,
            )
        except OperationFailure as error:
            # Two first arrivals of the same event raced, and the unique index
            # refused the loser. Both describe the same press: carry on with
            # the winner's row.
            if error.code != DUPLICATE_KEY:
                raise
            existing = await self._events.find_one({"device": device, "eventId": event_id})
            if existing is None:
                raise
            return Upserted(event=existing, existed=True)
        return Upserted(event=answer["value"], existed=bool(answer["lastErrorObject"].get("updatedExisting")))

    async def upgrade(self, event_id: ObjectId, *, rank: int, received_at: datetime) -> Document | None:
        """Raises the kind, if it's lower: the filter is the whole guarantee,
        so a stale ring after an upgrade changes nothing, and two upgrades at
        once have one winner. The row, or None if someone else won."""
        return await self._events.find_one_and_update(
            {"_id": event_id, "kindRank": {"$lt": rank}},
            {"$set": {"kindRank": rank, "receivedAt": received_at, "updatedAt": received_at}},
            return_document=ReturnDocument.AFTER,
        )

    async def page(
        self, device: ObjectId, *, filter_name: str, before: Cursor | None, limit: int, at: datetime
    ) -> list[Document]:
        """Up to `limit` rows, newest first by when they happened, older than
        `before`. A seek on {device, at}, so every page costs the same."""
        query: Document = {"device": device, **FILTERS.get(filter_name, {})}
        conditions: list[Document] = []
        if filter_name != "saved":
            # Saved, or still inside the week: due rows disappear on time, not
            # when the hourly sweep gets to them.
            conditions.append(
                {"$or": [{"savedAt": {"$ne": None}}, {"receivedAt": {"$gte": retention_cutoff(at)}}]}
            )
        if before is not None:
            conditions.append(
                {"$or": [{"at": {"$lt": before.at}}, {"at": before.at, "_id": {"$lt": before.id}}]}
            )
        if conditions:
            query["$and"] = conditions
        found = self._events.find(query).sort([("at", -1), ("_id", -1)]).limit(limit)
        return [event async for event in found]

    async def unread(self, marks: Sequence[tuple[ObjectId, datetime]]) -> dict[ObjectId, int]:
        """Per doorbell, how many alerts (rings and motion; not recordings)
        arrived after the person's mark: Node's newEventCountsByDevice, one
        aggregate for all their doorbells. Doorbells with none aren't there."""
        if not marks:
            return {}
        ranks = [RANK[kind] for kind in ALERT_KINDS]
        branches = [
            {"device": device, "receivedAt": {"$gt": mark}, "kindRank": {"$in": ranks}}
            for device, mark in marks
        ]
        rows = await self._events.aggregate(
            [{"$match": {"$or": branches}}, {"$group": {"_id": "$device", "count": {"$sum": 1}}}]
        )
        return {row["_id"]: row["count"] async for row in rows}

    async def delete_all(self, device: ObjectId) -> None:
        """Everything that happened at this doorbell (its purge)."""
        await self._events.delete_many({"device": device})

    async def find(self, device: ObjectId, event_id: str) -> Document | None:
        return await self._events.find_one({"device": device, "eventId": event_id})

    async def set_saved(
        self, device: ObjectId, event_id: str, saved_by: Document | None, at: datetime
    ) -> Document | None:
        """Saves (saved_by given) or unsaves the row, if it isn't already.
        The row as it is now, or None if nothing changed."""
        if saved_by is not None:
            guard: Document = {"savedAt": None}
            change: Document = {"savedAt": at, "savedBy": saved_by}
        else:
            guard = {"savedAt": {"$ne": None}}
            change = {"savedAt": None, "savedBy": None}
        return await self._events.find_one_and_update(
            {"device": device, "eventId": event_id, **guard},
            {"$set": {**change, "updatedAt": at}},
            return_document=ReturnDocument.AFTER,
        )

    # The hourly sweep (retention.py).

    async def expired(self, cutoff: datetime, *, batch: int) -> list[Document]:
        found = self._events.find(
            {"savedAt": None, "receivedAt": {"$lt": cutoff}}, {"device": 1, "eventId": 1}
        )
        return [event async for event in found.limit(batch)]

    async def delete_unsaved(self, ids: Sequence[ObjectId]) -> set[ObjectId]:
        """Deletes these rows, unless saved meanwhile. The ids actually deleted."""
        await self._events.delete_many({"_id": {"$in": list(ids)}, "savedAt": None})
        survivors = {
            event["_id"] async for event in self._events.find({"_id": {"$in": list(ids)}}, {"_id": 1})
        }
        return set(ids) - survivors
