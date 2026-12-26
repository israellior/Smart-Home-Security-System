"""The doorbells (`devices`) and who belongs to each (`memberships`), as far
as the modules that moved before Doorbells need them: which doorbell a
request is about, whether the caller belongs to it, and which doorbell is
calling.

Read as Node's models have them (models/Device.js, models/Membership.js),
since Node writes them until Doorbells moves.
"""

from dataclasses import dataclass
from datetime import datetime

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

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


_FIELDS = {"_id": 1, "deviceId": 1, "name": 1}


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
