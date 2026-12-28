"""A doorbell's update, as Node's rollout keeps it on the doorbell's own
document (services/updates/index.js):

    sent -> downloading -> installing -> rebooting      (the doorbell says)
         -> trial        it came back on the new version (its hello says)
         -> done         and was still on it after the rollback window
         -> rolled-back  it came back on the old one
    any of the first four -> failed                     (it said, or went quiet)

Here only the start (Update now) and its failure to go. Every other step
stays in Node until the doorbells' messages move: the doorbell's reports
and hello, and the five-minute tick (trials, the 3 a.m. offers, updates
gone quiet). Both servers start updates, so the start is claimed in the
write itself, as Node claims it: an update in flight or on trial is never
replaced, and the tick and someone pressing Update now at the same moment
can't both send one.
"""

from datetime import datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.doorbells import SOFTWARE_FIELDS, Software, software_of
from porchlight.shared.database import js_json
from porchlight.shared.resources import Document

IN_FLIGHT = ("sent", "downloading", "installing", "rebooting")
"""Node's IN_FLIGHT: offered, and not yet back."""

BUSY = (*IN_FLIGHT, "trial")
"""An update that mustn't be replaced: in flight, or back on its new
version and not yet past the rollback window."""


class Rollout:
    """A Repository over the doorbells' `update`: Node's updateSchema, all
    eight fields in its order (observed on the bench), with `updatedAt` as
    Mongoose's timestamps set it."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._devices = db["devices"]

    async def start(
        self, doorbell_id: ObjectId, *, version: str, from_version: str | None, at: datetime
    ) -> Software | None:
        """Marks `version` sent, if no update is in flight or on trial (`update:
        null` also matches a doorbell from before updates, which has none).
        The doorbell's software as it is after, or None when it was busy."""
        found = await self._devices.find_one_and_update(
            {"_id": doorbell_id, "$or": [{"update": None}, {"update.state": {"$nin": list(BUSY)}}]},
            {
                "$set": {
                    "update": {
                        "state": "sent",
                        "version": version,
                        "fromVersion": from_version,
                        "error": None,
                        "progress": None,
                        "startedAt": at,
                        "changedAt": at,
                        "finishedAt": None,
                    },
                    "updatedAt": at,
                }
            },
            projection=SOFTWARE_FIELDS,
            return_document=ReturnDocument.AFTER,
        )
        return software_of(found) if found else None

    async def failed(self, doorbell_id: ObjectId, *, error: str, at: datetime) -> Software | None:
        """Node's setState(device, "failed"): finished, with why. The
        doorbell's software as it is after; None if it's gone."""
        found = await self._devices.find_one_and_update(
            {"_id": doorbell_id},
            {
                "$set": {
                    "update.state": "failed",
                    "update.changedAt": at,
                    "update.error": error,
                    "update.progress": None,
                    "update.finishedAt": at,
                    "updatedAt": at,
                }
            },
            projection=SOFTWARE_FIELDS,
            return_document=ReturnDocument.AFTER,
        )
        return software_of(found) if found else None


def software_frame(software: Software) -> dict[str, object]:
    """What the app shows about a doorbell's software (Node's softwareOf),
    sent to everyone with it open on every change, as `software`."""
    return {
        "type": "software",
        "firmware": js_json(software.firmware),
        "update": js_json(software.update),
        "failedVersion": software.failed_version,
        "autoUpdate": software.auto_update,
    }
