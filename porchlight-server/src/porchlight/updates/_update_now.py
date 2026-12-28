"""Update now, with Node's answers word for word (controllers/
updateController.js requestUpdate, services/updates/index.js offerUpdate):

    POST /api/devices/{device}/update   the latest release, now rather than at 3 a.m.

Only the owner may. It is the same update the doorbell would take tonight,
only sooner, and the doorbell restarts for about a minute at the end, which
the app says before anyone presses it. Also how a release that rolled back
can be tried again by hand: the nightly schedule won't, but a person who
has read why may.

The doorbell downloads the bundle by a two-hour link and reports how it
goes through the doorbells' inbox, which Node reads (_rollout.py).
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from porchlight.doorbells import OwnerOf, software
from porchlight.shared.database import js_json, now
from porchlight.shared.resources import Resources, resources
from porchlight.updates._bundles import Bundles
from porchlight.updates._releases import Releases
from porchlight.updates._rollout import Rollout, software_frame
from porchlight.updates._routes import bundles

log = logging.getLogger(__name__)

NOT_FOUND = "Device not found"
NO_RELEASE = "No update has been published yet"
UP_TO_DATE = "Already up to date"
OFFLINE = "The doorbell is offline. It updates the next time it is online overnight."
NO_UPDATER = "This doorbell needs one manual update before it can update itself."
BUSY = "An update is already under way."
NOT_CONFIGURED = "Updates are not configured on this server."
UNREACHABLE = "The doorbell could not be reached"
"""Not an answer: why the update failed, as the app shows it afterwards."""

router = APIRouter()

TheResources = Annotated[Resources, Depends(resources)]
TheBundles = Annotated[Bundles | None, Depends(bundles)]


@router.post("/api/devices/{device}/update", status_code=202)
async def update_now(owner: OwnerOf, r: TheResources, store: TheBundles) -> dict[str, object]:
    """Asks the doorbell to install the latest release. Checked in Node's
    order; the claim comes last, in the write, so a doorbell is never sent
    two."""
    release = await Releases(r.db).latest()
    if release is None:
        raise HTTPException(status_code=404, detail=NO_RELEASE)
    doorbell = owner.doorbell.id
    found = await software(r.db, doorbell)
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if found.version == release.version:
        raise HTTPException(status_code=409, detail=UP_TO_DATE)
    if not found.online:
        raise HTTPException(status_code=409, detail=OFFLINE)
    # A bridge new enough to install updates says so in its hello. One that
    # doesn't would ignore the message, so it's never sent one.
    if not found.can("updater"):
        raise HTTPException(status_code=409, detail=NO_UPDATER)
    if store is None:
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED)

    url = await store.download_link(release.version)
    rollout = Rollout(r.db)
    started = await rollout.start(doorbell, version=release.version, from_version=found.version, at=now())
    if started is None:
        raise HTTPException(status_code=409, detail=BUSY)

    delivery = await r.link.send(
        found.device_id,
        {
            "type": "update",
            "version": release.version,
            "url": url,
            "bytes": release.size,
            "sha256": release.sha256,
        },
        online=found.online,
    )
    if not delivery.sent:
        failed = await rollout.failed(doorbell, error=UNREACHABLE, at=now())
        if failed is not None:
            await r.news.tell(doorbell, software_frame(failed))
        raise HTTPException(status_code=409, detail=OFFLINE)

    log.info("Update: offered %s to %s", release.version, found.device_id)
    await r.news.tell(doorbell, software_frame(started))
    return {"update": js_json(started.update)}
