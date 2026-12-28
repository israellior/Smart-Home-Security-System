"""How an event enters the system: Node's services/events/ingestEvent.js,
rule for rule, for an alert raised in the app, a clip's confirm, and (since
module 8) an alert sent through IoT Core (_from_doorbell.py). Node's inbox
reader runs its own copy of these rules, on the same rows, until module 8's
switch; the contract tests hold the two to the same answers.

The four rules (docs/server-brief.md in the device repo):

1. Dedupe on (eventId, kind), never eventId alone: the unique index on
   {device, eventId}, and the rank compared here.
2. motion → ring is an upgrade, ring → motion is ignored. A maximum, not a
   sequence, because after an outage the two arrive in either order.
3. A rejection is permanent (the doorbell drops that alert for good); a
   failure that may pass is raised, so the doorbell retries. Only what will
   still be wrong next time is rejected.
4. Nothing needs anything else to have arrived first.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any, cast

from porchlight import notifications
from porchlight.doorbells import Doorbell
from porchlight.events._events import ALERT_KINDS, RANK, Events, as_json
from porchlight.events._visitors import visitor_name
from porchlight.shared.database import MISSING, js_date, js_length, js_string, now
from porchlight.shared.resources import Document, Resources

log = logging.getLogger(__name__)

CREATED = "created"
UPGRADED = "upgraded"
DUPLICATE = "duplicate"
REJECTED = "rejected"

MAX_EVENT_ID = 128
MAX_META_BYTES = 2048


@dataclass(frozen=True)
class Ingested:
    outcome: str
    event: Document | None
    reason: str | None = None


def _rejected(reason: str) -> Ingested:
    return Ingested(outcome=REJECTED, event=None, reason=reason)


async def ingest(
    r: Resources, doorbell: Doorbell, *, event_id: object, kind: object, at: object, meta: object = MISSING
) -> Ingested:
    """Records the alert `kind` the doorbell saw at `at`, as event `event_id`.
    The values are as the client sent them (MISSING where it sent nothing)."""
    if not isinstance(kind, str) or kind not in ALERT_KINDS:
        # Alerts only: a recording is made by the server on a member's say-so.
        return _rejected(f'Unknown kind "{js_string(kind)}"')
    rank = RANK[kind]
    if not isinstance(event_id, str) or not event_id or js_length(event_id) > MAX_EVENT_ID:
        return _rejected("eventId must be a non-empty string")
    fired_at = js_date(at)
    if fired_at is None:
        return _rejected("`at` is not a valid timestamp")
    if meta is not MISSING and meta is not None and not _safe_meta(meta):
        # Dropped, not rejected (rule 3): losing a ring over an optional side
        # field is the wrong way round.
        log.warning(
            "Event %s from %s: meta dropped (not a small plain object)",
            event_id,
            doorbell.device_id or doorbell.id,
        )
        meta = MISSING
    stored_meta = cast(Document, meta) if isinstance(meta, dict) else {}

    events = Events(r.db)
    received_at = now()
    # $min on `at`: whichever of the motion and the ring lands first, the row
    # keeps the earlier time, when the visitor actually came.
    upserted = await events.upsert(
        device=doorbell.id,
        event_id=event_id,
        rank=rank,
        at=fired_at,
        meta=stored_meta,
        received_at=received_at,
    )
    current = upserted.event
    if not upserted.existed:
        await _announce(r, doorbell, current)
        return Ingested(outcome=CREATED, event=current)

    if current["kindRank"] < rank:
        upgraded = await events.upgrade(current["_id"], rank=rank, received_at=received_at)
        if upgraded is not None:
            # A ring is news even after its motion, with its own preference.
            await _announce(r, doorbell, upgraded)
            return Ingested(outcome=UPGRADED, event=upgraded)

    # A retry, a ring → motion (ignored), or an upgrade someone else won a
    # moment ago: the row is right, and nobody needs telling again.
    return Ingested(outcome=DUPLICATE, event=current)


async def _announce(r: Resources, doorbell: Doorbell, event: Document) -> None:
    """On a new row or an upgrade, never on a duplicate: part of the dedupe
    rule, not something each way in should be trusted to remember.

    The live news first, and awaited (Node's is emitted before the push): it
    is cheap, and anyone looking at Activity sees the row before its clip.
    The push after the answer, as in Node: the doorbell's acknowledgement
    mustn't wait on a push service."""
    visitor = await visitor_name(r.db, doorbell.id, event)
    shown = as_json(event)
    if visitor:
        shown["visitor"] = visitor
    await r.news.tell(doorbell.id, {"type": "event", "event": shown})
    alert = notifications.Alert(
        doorbell_id=doorbell.id,
        doorbell_name=doorbell.name,
        event_id=event["_id"],
        kind=shown.get("type", ""),
        at=event["at"],
        visitor=visitor,
    )
    r.background.start(notifications.send_alert(r, alert), what=f"Notifications for event {event['_id']}")


def _safe_meta(meta: object) -> bool:
    """A small, plain JSON object with keys MongoDB takes in an update."""
    if not isinstance(meta, dict):
        return False
    # Sized as JSON.stringify writes it.
    if len(json.dumps(meta, separators=(",", ":"), ensure_ascii=False).encode()) > MAX_META_BYTES:
        return False
    return not _unsafe_key(cast(dict[str, Any], meta))


def _unsafe_key(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            str(key).startswith("$") or "." in str(key) or _unsafe_key(inner)
            for key, inner in cast(dict[object, object], value).items()
        )
    if isinstance(value, list):
        return any(_unsafe_key(inner) for inner in cast(list[object], value))
    return False
