"""Limits on how often someone may do something, counted in the database.

Node kept these counts in one process's memory, so behind a load balancer
each copy would have counted on its own (quirk 3). Here every copy counts in one
place, the `ratelimits` collection, with no Redis to run. The windows are
fixed, as in Node: a burst across a window's edge can get twice the limit,
which is fine for a limit whose job is to stop floods, not to be exact.

A TTL index deletes each counter some time after its window ends. Until
then an ended window is simply started again.
"""

from dataclasses import dataclass
from datetime import timedelta

from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from porchlight.shared.database import now
from porchlight.shared.resources import Document

COLLECTION = "ratelimits"


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    retry_after: timedelta
    """How long until the window ends. Zero when allowed."""


class RateLimits:
    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._counters = db[COLLECTION]

    async def prepare(self) -> None:
        """Makes the TTL index once at start. Making it again changes nothing."""
        await self._counters.create_index("resetAt", expireAfterSeconds=0, name="resetAt_ttl")

    async def consume(self, name: str, key: str, *, limit: int, window: timedelta) -> Verdict:
        """Counts one attempt at `name` by `key`, and says whether it's within the limit."""
        counter_id = f"{name}:{key}"
        # Only plain operators ($inc, $set, upsert), which DocumentDB has.
        # A race to start a window ends in the unique _id: the loser counts
        # again, now in the winner's window.
        for _ in range(3):
            at = now()
            counter = await self._counters.find_one_and_update(
                {"_id": counter_id, "resetAt": {"$gt": at}},
                {"$inc": {"count": 1}},
                return_document=ReturnDocument.AFTER,
            )
            if counter is None:
                try:
                    counter = await self._counters.find_one_and_update(
                        {"_id": counter_id, "resetAt": {"$lte": at}},
                        {"$set": {"count": 1, "resetAt": at + window}},
                        upsert=True,
                        return_document=ReturnDocument.AFTER,
                    )
                except DuplicateKeyError:
                    continue
            if counter is None:  # pragma: no cover - an upsert always returns its document
                continue
            if counter["count"] <= limit:
                return Verdict(allowed=True, retry_after=timedelta(0))
            return Verdict(allowed=False, retry_after=counter["resetAt"] - at)
        raise RuntimeError(f"Could not count {name}: three races in a row")

    async def forget(self, name: str, key: str) -> None:
        """Starts `name` by `key` again from nothing, as Node's forget does:
        an attempt that worked forgives the misses before it."""
        await self._counters.delete_one({"_id": f"{name}:{key}"})
