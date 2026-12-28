"""The doorbells (`devices`) and who belongs to each (`memberships`), as far
as the modules that moved before Doorbells need them: which doorbell a
request is about, whether the caller belongs to it, which doorbell is
calling, its faces' revision, and its software and presence (what it may
be asked to do).

Read as Node's models have them (models/Device.js, models/Membership.js),
since Node writes them until Doorbells moves.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.shared.database import now
from porchlight.shared.resources import Document


@dataclass(frozen=True)
class Doorbell:
    id: ObjectId
    device_id: str | None
    """Its name on the hardware and in the bucket (porch-1, ct-k3j9xq2m). None
    for one made in the app, which has no hardware."""
    name: str


@dataclass(frozen=True)
class Credentialed:
    """A doorbell as its credential is checked."""

    doorbell: Doorbell
    credential_hash: str | None
    last_contact_at: datetime | None


@dataclass(frozen=True)
class FacesState:
    """A doorbell as the faces see it, read fresh: which list is current,
    what the doorbell last said about faces, and whether it's there."""

    device_id: str | None
    revision: int
    """Device.facesRevision: up by one at every change to the list."""
    reported: Document | None
    """What its last hello said (model, the revision it has); None when it
    can't recognise anyone, and would ignore a list."""
    online: bool
    """Node's isOnline: IoT Core's connect events keep `connected` true while
    it's there; a `connected` they didn't set says nothing."""

    @property
    def applied(self) -> bool:
        """Whether the doorbell has the current list."""
        if self.reported is None:
            return False
        has = self.reported.get("revision")
        return isinstance(has, int) and not isinstance(has, bool) and has == self.revision


@dataclass(frozen=True)
class Software:
    """A doorbell's software as Node's updates see it, read fresh: what its
    last hello said it runs and can do, the update in flight or the last
    one to finish, and whether it's there to be asked anything."""

    device_id: str | None
    online: bool
    """Node's isOnline, as for the faces."""
    firmware: Document | None
    """Its last hello: `version` (the bundle that put its system there),
    `updater` and `wifi` (whether it can take updates, and change networks,
    when asked), `kvsCall`, `reportedAt`. None before its first hello."""
    update: Document | None
    """Device.update: `state`, `version`, `fromVersion`, `error`, `progress`,
    `startedAt`, `changedAt`, `finishedAt`."""
    failed_version: str | None
    """A release that rolled back on it, not offered again on its own."""
    auto_update: bool
    """Updates at 3 a.m. unless the owner turned them off."""

    @property
    def version(self) -> str | None:
        found = self.firmware.get("version") if self.firmware else None
        return found if isinstance(found, str) else None

    def can(self, ability: str) -> bool:
        """What its last hello said it can do when asked (`updater`, `wifi`)."""
        return self.firmware is not None and self.firmware.get(ability) is True


SOFTWARE_FIELDS = {
    "deviceId": 1,
    "connected": 1,
    "presence": 1,
    "firmware": 1,
    "update": 1,
    "failedVersion": 1,
    "autoUpdate": 1,
}
"""What `software_of` reads, for a query that returns it."""

_FIELDS = {"_id": 1, "deviceId": 1, "name": 1}
_FACES_FIELDS = {"deviceId": 1, "facesRevision": 1, "faces": 1, "connected": 1, "presence": 1}


def _online(document: Document) -> bool:
    presence = document.get("presence")
    via = cast(dict[str, Any], presence).get("via") if isinstance(presence, dict) else None
    return via == "iot" and document.get("connected") is True


def _faces_state(document: Document) -> FacesState:
    revision = document.get("facesRevision")
    reported = document.get("faces")
    return FacesState(
        device_id=document.get("deviceId"),
        revision=revision if isinstance(revision, int) and not isinstance(revision, bool) else 0,
        reported=cast(Document, reported) if isinstance(reported, dict) else None,
        online=_online(document),
    )


def software_of(document: Document) -> Software:
    """A doorbell's software from its document (SOFTWARE_FIELDS at least),
    read leniently, as Mongoose fills in what isn't there."""
    firmware = document.get("firmware")
    update = document.get("update")
    failed = document.get("failedVersion")
    return Software(
        device_id=document.get("deviceId"),
        online=_online(document),
        firmware=cast(Document, firmware) if isinstance(firmware, dict) else None,
        update=cast(Document, update) if isinstance(update, dict) else None,
        failed_version=failed if isinstance(failed, str) else None,
        auto_update=document.get("autoUpdate") is not False,
    )


def _doorbell(document: Document) -> Doorbell:
    return Doorbell(id=document["_id"], device_id=document.get("deviceId"), name=document.get("name", ""))


class Doorbells:
    """A Repository over `devices`."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._devices = db["devices"]

    async def find(self, doorbell_id: ObjectId) -> Doorbell | None:
        found = await self._devices.find_one({"_id": doorbell_id}, _FIELDS)
        return _doorbell(found) if found else None

    async def by_device_id(self, device_id: str) -> Credentialed | None:
        found = await self._devices.find_one(
            {"deviceId": device_id}, {**_FIELDS, "credentialHash": 1, "lastContactAt": 1}
        )
        if found is None:
            return None
        return Credentialed(
            doorbell=_doorbell(found),
            credential_hash=found.get("credentialHash"),
            last_contact_at=found.get("lastContactAt"),
        )

    async def software(self, doorbell_id: ObjectId) -> Software | None:
        found = await self._devices.find_one({"_id": doorbell_id}, SOFTWARE_FIELDS)
        return software_of(found) if found else None

    async def faces_state(self, doorbell_id: ObjectId) -> FacesState | None:
        found = await self._devices.find_one({"_id": doorbell_id}, _FACES_FIELDS)
        return _faces_state(found) if found else None

    async def faces_changed(self, doorbell_id: ObjectId) -> FacesState | None:
        """Raises the list's revision, as Node's findByIdAndUpdate does
        (Mongoose's timestamps set updatedAt too). The doorbell as it is after."""
        found = await self._devices.find_one_and_update(
            {"_id": doorbell_id},
            {"$inc": {"facesRevision": 1}, "$set": {"updatedAt": now()}},
            projection=_FACES_FIELDS,
            return_document=ReturnDocument.AFTER,
        )
        return _faces_state(found) if found else None

    async def contacted(self, doorbell_id: ObjectId, at: datetime) -> None:
        """Notes when the doorbell last called. Node's save() sets updatedAt too."""
        await self._devices.update_one({"_id": doorbell_id}, {"$set": {"lastContactAt": at, "updatedAt": at}})


class Memberships:
    """A Repository over `memberships`."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._memberships = db["memberships"]

    async def role(self, doorbell_id: ObjectId, user_id: ObjectId) -> str | None:
        """Their role ("owner" or "member"), or None for someone who doesn't belong to it."""
        found = await self._memberships.find_one({"device": doorbell_id, "user": user_id}, {"role": 1})
        return found.get("role", "member") if found else None

    async def wanting(self, doorbell_id: ObjectId, preference: str) -> list[ObjectId]:
        """The people on this doorbell with this preference on (notifRing, notifMotion)."""
        found = self._memberships.find({"device": doorbell_id, preference: True}, {"user": 1})
        return [document["user"] async for document in found]
