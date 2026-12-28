"""A doorbell's update, as Node's rollout keeps it on the doorbell's own
document (services/updates/index.js):

    sent -> downloading -> installing -> rebooting      (the doorbell says)
         -> trial        it came back on the new version (its hello says)
         -> done         and was still on it after the rollback window
         -> rolled-back  it came back on the old one
    any of the first four -> failed                     (it said, or went quiet)

Every step since module 8: the start (Update now, and the round's 3 a.m.
offers: _offer.py), the doorbell's reports and hello (_reports.py), and the
round's trials and updates gone quiet (_round.py). Until Node's own round
is switched off, both servers start updates, so the start is claimed in the
write itself, as Node claims it: an update in flight or on trial is never
replaced, and the round and someone pressing Update now at the same moment
can't both send one. Each later step is matched in its write on the state
it moves on from, so two readers of the same news can't both move it.
"""

from collections.abc import AsyncIterator, Mapping
from datetime import datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.doorbells import SOFTWARE_FIELDS, Software, software_of
from porchlight.shared.database import js_json, now
from porchlight.shared.resources import Document

IN_FLIGHT = ("sent", "downloading", "installing", "rebooting")
"""Node's IN_FLIGHT: offered, and not yet back."""

BUSY = (*IN_FLIGHT, "trial")
"""An update that mustn't be replaced: in flight, or back on its new
version and not yet past the rollback window."""

FINISHED = ("done", "failed", "rolled-back")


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
        return await self.set_state(doorbell_id, "failed", error=error, at=at)

    async def set_state(
        self,
        doorbell_id: ObjectId,
        state: str,
        *,
        at: datetime,
        error: str | None = None,
        failed_version: str | None = None,
        only_if: Mapping[str, object] | None = None,
    ) -> Software | None:
        """Node's setState: the update moves to `state` now, with why if it
        failed, its progress cleared, and finished if it's over. With
        `failed_version` the release is not offered on its own again.
        `only_if` is what must still be true of the doorbell for it to move.
        The doorbell's software as it is after; None if it's gone, or
        `only_if` no longer held."""
        fields: dict[str, object] = {
            "update.state": state,
            "update.changedAt": at,
            "update.error": error,
            "update.progress": None,
        }
        if state in FINISHED:
            fields["update.finishedAt"] = at
        if failed_version is not None:
            fields["failedVersion"] = failed_version
        found = await self._devices.find_one_and_update(
            {"_id": doorbell_id, **(only_if or {})},
            {"$set": {**fields, "updatedAt": at}},
            projection=SOFTWARE_FIELDS,
            return_document=ReturnDocument.AFTER,
        )
        return software_of(found) if found else None

    async def reported(
        self,
        doorbell_id: ObjectId,
        *,
        state: str,
        version: str,
        progress: float | None,
        error: str | None,
        said_at: datetime,
    ) -> Software | None:
        """What the doorbell said about the update it is installing (Node's
        handleUpdateStatus): matched on that version, so a report from an
        update given up on can't move a newer one; and on time, so a late
        "downloading" can't take back an "installing". The change is stamped
        with when the doorbell said it, so the next report is measured
        against the doorbell's clock, not against when this got to it. The
        software after; None when it didn't count."""
        fields: dict[str, object] = {
            "update.state": state,
            "update.changedAt": said_at,
            "update.progress": progress if state == "downloading" else None,
            "update.error": error if state == "failed" else None,
        }
        if state == "failed":
            fields["update.finishedAt"] = said_at
        found = await self._devices.find_one_and_update(
            {
                "_id": doorbell_id,
                "update.version": version,
                "update.state": {"$in": list(IN_FLIGHT)},
                "update.changedAt": {"$lte": said_at},
            },
            {"$set": {**fields, "updatedAt": now()}},
            projection=SOFTWARE_FIELDS,
            return_document=ReturnDocument.AFTER,
        )
        return software_of(found) if found else None

    async def firmware_reported(
        self,
        doorbell_id: ObjectId,
        *,
        firmware: Mapping[str, object],
        setup_ssid: str | None,
        said_at: datetime,
    ) -> Software | None:
        """What a hello says the doorbell runs and can do (Node's
        onDeviceHello), if it is newer than the last hello stored: through
        the queue an old one can land late, and would put the old version
        back. Its setup network is kept when a hello doesn't carry it: it
        is what the app needs when the doorbell is offline. The software
        after; None when the hello was older."""
        fields: dict[str, object] = {"firmware": dict(firmware)}
        if setup_ssid:
            fields["setupSsid"] = setup_ssid
        found = await self._devices.find_one_and_update(
            {
                "_id": doorbell_id,
                "$or": [
                    {"firmware": None},
                    {"firmware.reportedAt": None},
                    {"firmware.reportedAt": {"$lte": said_at}},
                ],
            },
            {"$set": {**fields, "updatedAt": now()}},
            projection=SOFTWARE_FIELDS,
            return_document=ReturnDocument.AFTER,
        )
        return software_of(found) if found else None

    async def in_state(self, states: tuple[str, ...], *, changed_before: datetime) -> list[Software]:
        """The doorbells whose update is in one of `states` and hasn't changed
        since `changed_before`: trials past the window, updates gone quiet."""
        found = self._devices.find(
            {"update.state": {"$in": list(states)}, "update.changedAt": {"$lt": changed_before}},
            SOFTWARE_FIELDS,
        )
        return [software_of(document) async for document in found]

    def may_update_tonight(self) -> AsyncIterator[Document]:
        """The doorbells that could take tonight's update: online, able to
        update themselves, and not turned off by their owner (Node's query),
        with their time zone. Read one batch at a time, not all at once."""
        return aiter(
            self._devices.find(
                {"connected": True, "firmware.updater": True, "autoUpdate": True},
                {**SOFTWARE_FIELDS, "timeZone": 1},
            )
        )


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
