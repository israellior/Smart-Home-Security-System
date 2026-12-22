"""The doorbells' software releases, in `releases`.

Kept exactly as Node's model has them (models/Release.js), because Node's
rollout reads them until it moves: the five-minute tick offers the newest
published release each night, and Update now offers it at once.

    uploading   registered, the bundle may not be in the bucket yet
    published   checked in the bucket; the newest is what doorbells get
"""

import enum
import logging
from dataclasses import dataclass
from datetime import datetime

from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError, OperationFailure

from porchlight.shared.database import now
from porchlight.shared.resources import Document

log = logging.getLogger(__name__)

INDEX_CONFLICTS = (85, 86)
"""IndexOptionsConflict and IndexKeySpecsConflict."""


@dataclass(frozen=True)
class Release:
    version: str
    notes: str
    size: int
    """In bytes (the document's `bytes`)."""
    sha256: str
    published: bool
    published_at: datetime | None


class Registered(enum.Enum):
    NEW = "new"
    """Registered, or registered again before publishing (how a failed upload is retried)."""
    SAME_AS_PUBLISHED = "same-as-published"
    """Already published, with this very bundle: the publish script run
    again to roll the fleet back to it."""
    PUBLISHED = "published"
    """Already published with another bundle, which is never replaced:
    doorbells may already be running what it describes."""


class Releases:
    """A Repository: the routes ask for releases, and only this class knows
    they are documents. When the data moves to PostgreSQL, this class is
    what changes."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._releases = db["releases"]

    async def prepare(self) -> None:
        """The indexes Node's Mongoose makes, with its names and options, so
        making them again changes nothing, and they stay once Node is gone.
        The unique version is what keeps a published release from being
        registered over. One that exists with other options is left as it is."""
        await self._index([("version", 1)], "version_1", unique=True)
        await self._index([("status", 1), ("publishedAt", -1)], "status_1_publishedAt_-1")

    async def _index(self, keys: list[tuple[str, int]], name: str, *, unique: bool = False) -> None:
        # `unique` only where Node has it: unique=False would be an option
        # Node's index doesn't have.
        try:
            if unique:
                await self._releases.create_index(keys, name=name, unique=True, background=True)
            else:
                await self._releases.create_index(keys, name=name, background=True)
        except OperationFailure as error:
            if error.code not in INDEX_CONFLICTS:
                raise
            log.warning("releases: index %s exists with other options; left as it is", name)

    async def latest(self) -> Release | None:
        """The newest published release: what every doorbell is brought to."""
        found = await self._releases.find_one({"status": "published"}, sort=[("publishedAt", -1)])
        return _release(found)

    async def find(self, version: str) -> Release | None:
        return _release(await self._releases.find_one({"version": version}))

    async def register(self, *, version: str, notes: str, size: int, sha256: str) -> Registered:
        """Registers a release, or registers it again until it is published.

        Whether it's published is decided in the write itself: the filter
        leaves a published one out, so the upsert runs into the unique
        version instead of replacing it."""
        at = now()
        update = {
            "$set": {"notes": notes, "bytes": size, "sha256": sha256, "status": "uploading", "updatedAt": at},
            "$setOnInsert": {"createdAt": at, "publishedAt": None, "__v": 0},
        }
        unpublished = {"version": version, "status": {"$ne": "published"}}
        try:
            await self._releases.update_one(unpublished, update, upsert=True)
            return Registered.NEW
        except DuplicateKeyError:
            pass
        existing = await self.find(version)
        if existing is not None and existing.published:
            same = (existing.size, existing.sha256) == (size, sha256)
            return Registered.SAME_AS_PUBLISHED if same else Registered.PUBLISHED
        # Two registrations of a new version at once: the other inserted it.
        await self._releases.update_one(unpublished, {"$set": update["$set"]})
        return Registered.NEW

    async def publish(self, release: Release) -> Release | None:
        """Makes `release` the newest published one, as it was read: None if
        it was registered again meanwhile. Publishing a published one again
        makes it the newest once more, which is how the fleet is rolled back."""
        at = now()
        found = await self._releases.find_one_and_update(
            {"version": release.version, "bytes": release.size, "sha256": release.sha256},
            {"$set": {"status": "published", "publishedAt": at, "updatedAt": at}},
            return_document=ReturnDocument.AFTER,
        )
        return _release(found)


def _release(found: Document | None) -> Release | None:
    if found is None:
        return None
    return Release(
        version=found["version"],
        notes=found.get("notes", ""),
        size=found["bytes"],
        sha256=found["sha256"],
        published=found.get("status") == "published",
        published_at=found.get("publishedAt"),
    )
