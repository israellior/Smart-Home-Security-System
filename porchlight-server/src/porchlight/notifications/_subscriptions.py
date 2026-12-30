"""Browsers' push subscriptions, in `pushsubscriptions`.

Kept exactly as Node's model had them (models/PushSubscription.js): Node's
alert sender read them until Events moved and its account routes deleted
them until Accounts moved, and every browser that subscribed before is
still in them, with Node's indexes (prepare).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from porchlight.shared.database import ensure_index, now
from porchlight.shared.resources import Document

MAX_PER_PERSON = 20
"""Each person's newest 20 are kept, as in Node: a browser that subscribes
afresh every time it's reinstalled can't pile up rows forever."""


@dataclass(frozen=True)
class Subscription:
    id: ObjectId
    endpoint: str
    p256dh: str
    auth: str


def _subscription(found: Document) -> Subscription:
    # Read leniently: one malformed document (Node saved any text: quirk 9)
    # must fail its own push, not everyone's.
    stored = found.get("keys")
    keys = cast(dict[str, object], stored) if isinstance(stored, dict) else {}
    return Subscription(
        id=found["_id"],
        endpoint=str(found.get("endpoint", "")),
        p256dh=str(keys.get("p256dh", "")),
        auth=str(keys.get("auth", "")),
    )


class Subscriptions:
    """A Repository: the routes ask for subscriptions, and only this class
    knows they are documents. When the data moves to PostgreSQL, this class
    is what changes."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._subscriptions = db["pushsubscriptions"]

    async def prepare(self) -> None:
        """Node's indexes, with Mongoose's names and options: a person's
        browsers found at once, and each browser saved once (`save` relies
        on the second of two saves at once being refused)."""
        await ensure_index(self._subscriptions, [("user", 1)], name="user_1")
        await ensure_index(self._subscriptions, [("endpoint", 1)], name="endpoint_1", unique=True)

    async def save(self, *, user: ObjectId, endpoint: str, p256dh: str, auth: str, user_agent: str) -> None:
        """Saves the browser's subscription as this person's. Saving the same
        endpoint again, for anyone, takes it over: it's one browser."""
        at = now()
        update = {
            "$set": {
                "user": user,
                "keys": {"p256dh": p256dh, "auth": auth},
                "userAgent": user_agent,
                "updatedAt": at,
            },
            "$setOnInsert": {"createdAt": at, "lastUsedAt": None, "__v": 0},
        }
        try:
            await self._subscriptions.update_one({"endpoint": endpoint}, update, upsert=True)
        except DuplicateKeyError:
            # Two saves of a new endpoint at once: the other inserted it, so update it.
            await self._subscriptions.update_one({"endpoint": endpoint}, update)

        extra = (
            self._subscriptions.find({"user": user}, {"_id": 1}).sort("updatedAt", -1).skip(MAX_PER_PERSON)
        )
        ids = [document["_id"] async for document in extra]
        if ids:
            await self._subscriptions.delete_many({"_id": {"$in": ids}})

    async def delete(self, *, user: ObjectId, endpoint: str) -> None:
        await self._subscriptions.delete_one({"endpoint": endpoint, "user": user})

    async def delete_all(self, user: ObjectId) -> None:
        """Every browser this person subscribed: signing out everywhere, or
        the account deleted. Each would go on showing their alerts without
        ever presenting a token."""
        await self._subscriptions.delete_many({"user": user})

    async def find(self, *, user: ObjectId, endpoint: str) -> Subscription | None:
        found = await self._subscriptions.find_one({"endpoint": endpoint, "user": user})
        return _subscription(found) if found else None

    async def of_people(self, users: Sequence[ObjectId]) -> dict[ObjectId, list[Subscription]]:
        """Each person's subscriptions, in one query for everyone."""
        by_person: dict[ObjectId, list[Subscription]] = {}
        async for found in self._subscriptions.find({"user": {"$in": list(users)}}):
            by_person.setdefault(found["user"], []).append(_subscription(found))
        return by_person

    async def record(self, *, delivered: Sequence[ObjectId], gone: Sequence[ObjectId]) -> None:
        """Forgets the subscriptions a push service called dead, and marks the ones that worked."""
        if gone:
            await self._subscriptions.delete_many({"_id": {"$in": list(gone)}})
        if delivered:
            at = now()
            await self._subscriptions.update_many(
                {"_id": {"$in": list(delivered)}}, {"$set": {"lastUsedAt": at, "updatedAt": at}}
            )
