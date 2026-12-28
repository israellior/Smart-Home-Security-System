"""The doorbells (`devices`) and who belongs to each (`memberships`):
Repositories (GoF) over the two collections, so the rest of the module asks
for doorbells and memberships and only this file knows they are documents.
When the data moves to PostgreSQL, this is what changes.

Written and read exactly as Node's models have them (models/Device.js,
models/Membership.js), field for field and in Mongoose's order, since Node
still reads them all and writes them too (its doorbells' messages, deleting).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.shared.database import ensure_index, now
from porchlight.shared.resources import Document

DEFAULTS: dict[str, object] = {
    "name": "Front Door",
    "location": "",
    "sensitivity": "standard",
    "connected": False,
    "presence": None,
    "credentialHash": None,
    "provisionedAt": None,
    "iotCertificateId": None,
    "iotCertificateIssuedAt": None,
    "video": None,
    "lastContactAt": None,
    "claimCodeHash": None,
    "claimedAt": None,
    "firmware": None,
    "setupSsid": None,
    "autoUpdate": True,
    "timeZone": None,
    "update": None,
    "failedVersion": None,
    "motionAlertedAt": None,
    "facesRevision": 0,
    "faces": None,
}
"""A doorbell's fields with a default, in the model's order: what a new one
is written with, and what Mongoose fills in when it reads one without them.
shareCode and deviceId have none: they are there only once set."""

PART_DEFAULTS: dict[str, dict[str, object]] = {
    "presence": {"version": None},
    "firmware": {"version": None, "updater": False, "wifi": False, "kvsCall": False, "reportedAt": None},
    "update": {"fromVersion": None, "error": None, "progress": None, "finishedAt": None},
    "faces": {"model": None, "revision": None, "reportedAt": None},
}
"""The defaults inside the parts that have them, filled in the same way."""

NOTIFICATIONS: dict[str, bool] = {"notifMotion": True, "notifRing": True, "notifDaily": False}
"""A person's notification settings on a doorbell, with their defaults."""


def as_read(document: Document) -> Document:
    """A doorbell's document as Mongoose reads it: the defaults of the fields
    it lacks (first, as Mongoose puts them), then what's stored, each part
    with its own missing defaults after what it has."""
    read: Document = {key: value for key, value in DEFAULTS.items() if key not in document}
    for key, value in document.items():
        defaults = PART_DEFAULTS.get(key)
        if defaults is not None and isinstance(value, dict):
            part = cast(Document, value)
            value = {**part, **{name: default for name, default in defaults.items() if name not in part}}
        read[key] = value
    return read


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

    async def prepare(self) -> None:
        """Node's indexes, with Mongoose's names and options: a doorbell's name
        on the hardware, its share code and its claim code's hash are each
        unique where they're set."""
        for field in ("deviceId", "shareCode", "claimCodeHash"):
            await ensure_index(
                self._devices,
                [(field, 1)],
                name=f"{field}_1",
                unique=True,
                partialFilterExpression={field: {"$type": "string"}},
            )

    async def create(self, *, name: str, location: str) -> Document:
        """A doorbell made in the app, with no hardware yet: Node's document,
        every default written out, as Mongoose writes them."""
        at = now()
        document: Document = {
            "_id": ObjectId(),
            **DEFAULTS,
            "name": name,
            "location": location,
            "createdAt": at,
            "updatedAt": at,
            "__v": 0,
        }
        await self._devices.insert_one(document)
        return document

    async def document(self, doorbell_id: ObjectId) -> Document | None:
        """The whole document, as stored."""
        return await self._devices.find_one({"_id": doorbell_id})

    async def documents(self, doorbell_ids: Sequence[ObjectId]) -> dict[ObjectId, Document]:
        """These doorbells' documents, by id; the ones that are gone aren't there."""
        if not doorbell_ids:
            return {}
        found = self._devices.find({"_id": {"$in": list(doorbell_ids)}})
        return {document["_id"]: document async for document in found}

    async def with_share_code(self, code: str) -> Document | None:
        return await self._devices.find_one({"shareCode": code})

    async def with_claim_hash(self, claim_hash: str) -> Document | None:
        return await self._devices.find_one({"claimCodeHash": claim_hash})

    async def change(self, doorbell_id: ObjectId, fields: Mapping[str, object]) -> Document | None:
        """Sets these fields, and updatedAt with them, as Node's save() writes
        the ones that changed. The doorbell after, or None if it's gone. A
        share code already taken raises DuplicateKeyError."""
        return await self._devices.find_one_and_update(
            {"_id": doorbell_id},
            {"$set": {**fields, "updatedAt": now()}},
            return_document=ReturnDocument.AFTER,
        )

    async def drop_share_code(self, doorbell_id: ObjectId) -> Document | None:
        """No share code any more (Node's $unset), so nobody new can join with one."""
        return await self._devices.find_one_and_update(
            {"_id": doorbell_id},
            {"$unset": {"shareCode": ""}, "$set": {"updatedAt": now()}},
            return_document=ReturnDocument.AFTER,
        )

    async def claim(self, doorbell_id: ObjectId) -> Document | None:
        """Marks the doorbell claimed, if nobody has yet: the check and the
        write are one, so of two people claiming at once only one gets it.
        The doorbell after, or None for the one who didn't."""
        at = now()
        return await self._devices.find_one_and_update(
            {"_id": doorbell_id, "claimedAt": None},
            {"$set": {"claimedAt": at, "updatedAt": at}},
            return_document=ReturnDocument.AFTER,
        )

    async def unclaim(self, doorbell_id: ObjectId) -> None:
        """Undoes a claim whose owner couldn't be written, so the code still works."""
        await self._devices.update_one(
            {"_id": doorbell_id}, {"$set": {"claimedAt": None, "updatedAt": now()}}
        )

    async def find(self, doorbell_id: ObjectId) -> Doorbell | None:
        found = await self._devices.find_one({"_id": doorbell_id}, _FIELDS)
        return _doorbell(found) if found else None

    async def several(self, doorbell_ids: Sequence[ObjectId]) -> list[Doorbell]:
        """These doorbells; the ones that are gone aren't there."""
        if not doorbell_ids:
            return []
        found = self._devices.find({"_id": {"$in": list(doorbell_ids)}}, _FIELDS).sort("_id", 1)
        return [_doorbell(document) async for document in found]

    async def delete(self, doorbell_id: ObjectId) -> None:
        await self._devices.delete_one({"_id": doorbell_id})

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

    async def prepare(self) -> None:
        """Node's indexes, with Mongoose's names and options. Someone is on a
        doorbell once, and a doorbell has one owner at most: enforced by the
        database, so two people claiming at once can't both become it."""
        memberships = self._memberships
        await ensure_index(memberships, [("device", 1)], name="device_1")
        await ensure_index(memberships, [("user", 1)], name="user_1")
        await ensure_index(memberships, [("device", 1), ("user", 1)], name="device_1_user_1", unique=True)
        await ensure_index(
            memberships,
            [("device", 1), ("role", 1)],
            name="device_1_role_1",
            unique=True,
            partialFilterExpression={"role": "owner"},
        )

    async def get(self, doorbell_id: ObjectId, user_id: ObjectId) -> Document | None:
        """This person's membership of this doorbell, the whole document."""
        return await self._memberships.find_one({"device": doorbell_id, "user": user_id})

    async def of_person(self, user_id: ObjectId) -> list[Document]:
        """Everything this person is on, in the order they joined."""
        found = self._memberships.find({"user": user_id}).sort([("createdAt", 1), ("_id", 1)])
        return [document async for document in found]

    async def of_doorbell(self, doorbell_id: ObjectId) -> list[Document]:
        """Everyone on this doorbell, in the order they joined."""
        found = self._memberships.find({"device": doorbell_id}).sort([("createdAt", 1), ("_id", 1)])
        return [document async for document in found]

    async def add(self, doorbell_id: ObjectId, user_id: ObjectId, role: str) -> Document:
        """Puts someone on a doorbell, as Node's Membership.create writes it.
        Raises DuplicateKeyError if they're on it already, or if it's an owner
        for a doorbell that has one."""
        at = now()
        document: Document = {
            "_id": ObjectId(),
            "device": doorbell_id,
            "user": user_id,
            "role": role,
            **NOTIFICATIONS,
            "lastSeenAt": None,
            "createdAt": at,
            "updatedAt": at,
            "__v": 0,
        }
        await self._memberships.insert_one(document)
        return document

    async def has_owner(self, doorbell_id: ObjectId) -> bool:
        return (
            await self._memberships.find_one({"device": doorbell_id, "role": "owner"}, {"_id": 1}) is not None
        )

    async def change(self, membership_id: ObjectId, fields: Mapping[str, object]) -> Document | None:
        """Sets these fields (the notification settings, the seen mark) and
        updatedAt, as Node's save(). The membership after, or None if it's gone."""
        return await self._memberships.find_one_and_update(
            {"_id": membership_id},
            {"$set": {**fields, "updatedAt": now()}},
            return_document=ReturnDocument.AFTER,
        )

    async def owned_by(self, user_id: ObjectId) -> list[ObjectId]:
        """The doorbells this person owns."""
        found = self._memberships.find({"user": user_id, "role": "owner"}, {"device": 1}).sort("_id", 1)
        return [document["device"] async for document in found if "device" in document]

    async def remove(self, membership_id: ObjectId) -> None:
        await self._memberships.delete_one({"_id": membership_id})

    async def remove_person(self, user_id: ObjectId) -> None:
        """This person, from every doorbell they're on."""
        await self._memberships.delete_many({"user": user_id})

    async def remove_doorbell(self, doorbell_id: ObjectId) -> None:
        """Everyone, from this doorbell."""
        await self._memberships.delete_many({"device": doorbell_id})

    async def role(self, doorbell_id: ObjectId, user_id: ObjectId) -> str | None:
        """Their role ("owner" or "member"), or None for someone who doesn't belong to it."""
        found = await self._memberships.find_one({"device": doorbell_id, "user": user_id}, {"role": 1})
        return found.get("role", "member") if found else None

    async def wanting(self, doorbell_id: ObjectId, preference: str) -> list[ObjectId]:
        """The people on this doorbell with this preference on (notifRing, notifMotion)."""
        found = self._memberships.find({"device": doorbell_id, preference: True}, {"user": 1})
        return [document["user"] async for document in found]
