"""An alert the doorbell sends through IoT Core, from the inbox (module 8):
Node's handleEvent. Stored by the same four rules as one sent over HTTPS
(_ingest.py), then answered with `event-ack`, which the doorbell's outbox
waits for.

The answer names the kind that was sent, not the kind now stored: the
doorbell dedupes its outbox by (eventId, kind), so a motion acknowledged as
"ring" because a later press upgraded the row would leave the motion
looking unsent for ever. A rejection is acknowledged too, with ok false and
why, and the doorbell drops that alert for good. A failure that may pass
(the database down) raises, so no answer goes, the inbox tries again, and
the doorbell would send it again anyway.

An answer that can't be delivered needs nothing more: the doorbell sends
the alert again, it is stored as the duplicate it is, and answered again.
"""

from collections.abc import Mapping
from typing import Any

from porchlight.doorbells import Doorbell
from porchlight.events._ingest import REJECTED, ingest
from porchlight.shared.database import MISSING
from porchlight.shared.resources import Resources


async def from_doorbell(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any]) -> None:
    event_id, kind = frame.get("eventId", MISSING), frame.get("kind", MISSING)
    result = await ingest(
        r,
        doorbell,
        event_id=event_id,
        kind=kind,
        at=frame.get("at", MISSING),
        meta=frame.get("meta", MISSING),
    )
    # As JSON.stringify writes Node's: a field the doorbell left out stays out.
    answer: dict[str, object] = {"type": "event-ack"}
    if event_id is not MISSING:
        answer["eventId"] = event_id
    if kind is not MISSING:
        answer["kind"] = kind
    if result.outcome == REJECTED:
        answer |= {"ok": False, "error": result.reason}
    else:
        answer["ok"] = True
    await r.link.send(doorbell.device_id, answer, online=True)
