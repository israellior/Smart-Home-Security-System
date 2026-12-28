"""Offering one doorbell one release: Node's offerUpdate, after its checks.
Shared by Update now (_update_now.py), which answers each refusal in its
own words, and the round's 3 a.m. offers (_round.py), which check first
whether the doorbell is due.

The update is claimed in the write before the message goes (Rollout.start),
so the round and someone pressing Update now at the same moment can't both
send one. A message that can't be sent fails the update at once, with why,
so nobody waits on an update that never left.
"""

import enum
import logging
from dataclasses import dataclass

from bson import ObjectId

from porchlight.doorbells import Software
from porchlight.shared.database import now
from porchlight.shared.resources import Resources
from porchlight.updates._bundles import Bundles
from porchlight.updates._releases import Release
from porchlight.updates._rollout import Rollout, software_frame

log = logging.getLogger(__name__)

UNREACHABLE = "The doorbell could not be reached"
"""Why the update failed, as the app shows it afterwards."""


class Offered(enum.Enum):
    SENT = "sent"
    BUSY = "busy"
    """An update was already in flight or on trial: nothing was sent."""
    UNREACHABLE = "unreachable"
    """Claimed, but the message didn't go: the update is marked failed."""


@dataclass(frozen=True)
class Offer:
    outcome: Offered
    software: Software | None
    """The doorbell's software after: the update sent, or failed."""


async def offer(
    r: Resources, doorbell_id: ObjectId, found: Software, release: Release, store: Bundles
) -> Offer:
    """Claims the update and sends it. Everyone with the doorbell open is told
    what became of it."""
    url = await store.download_link(release.version)
    rollout = Rollout(r.db)
    started = await rollout.start(doorbell_id, version=release.version, from_version=found.version, at=now())
    if started is None:
        return Offer(Offered.BUSY, None)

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
        failed = await rollout.failed(doorbell_id, error=UNREACHABLE, at=now())
        if failed is not None:
            await r.news.tell(doorbell_id, software_frame(failed))
        return Offer(Offered.UNREACHABLE, failed)

    log.info("Update: offered %s to %s", release.version, found.device_id)
    await r.news.tell(doorbell_id, software_frame(started))
    return Offer(Offered.SENT, started)
