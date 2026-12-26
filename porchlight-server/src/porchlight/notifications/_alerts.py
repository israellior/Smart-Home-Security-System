"""A doorbell's alert, pushed to everyone on it who asked to hear about
that kind, as Node's services/notifications/index.js does.

Everyone on a doorbell sees every event in Activity; this is only about
buzzing a phone, which each person chooses per doorbell. Each attempt is
logged in `notificationdeliveries` (Node's NotificationDelivery), which is
how "why didn't I get an alert?" gets an answer: preference off, no
subscription, refused by the push service, or a channel not set up.

The query count is fixed, not one per person: the members who want it, the
ones of them still here, all their subscriptions, one write for the log.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from bson import ObjectId

from porchlight import accounts, doorbells
from porchlight.notifications._routes import web_push
from porchlight.notifications._subscriptions import Subscription, Subscriptions
from porchlight.notifications._webpush import Outcome, WebPush
from porchlight.shared.database import now
from porchlight.shared.resources import Resources

log = logging.getLogger(__name__)

PREFERENCE = {"motion": "notifMotion", "ring": "notifRing"}
"""Which preference lets each kind through. A kind with none notifies nobody,
which is right for a kind added later until someone decides who hears it."""

MOTION_COOLDOWN = timedelta(minutes=3)
"""Walking up the path, standing there and walking away is one visit and a
dozen motion alerts; only the first in this window buzzes a phone. Rings are
never held back."""

STALE_AFTER = timedelta(minutes=10)
"""What a doorbell held through an outage belongs in Activity, not on a lock
screen as if it were happening now."""

CONCURRENCY = 32
"""Requests to the push services in flight at once."""

WEBPUSH_NOT_SET_UP = "webPush not configured (VAPID keys missing)"
EMAIL_NOT_SET_UP = "email not configured (no SMTP_URL or EMAIL_API_KEY)"
NO_SUBSCRIPTION = "no push subscription for this user"

Status = Literal["sent", "failed", "skipped"]


@dataclass(frozen=True)
class Alert:
    """An event someone may want to hear about."""

    doorbell_id: ObjectId
    doorbell_name: str
    event_id: ObjectId
    """The row's _id, for the delivery log."""
    kind: str
    at: datetime
    """When the sensor fired."""
    visitor: str | None
    """Who the doorbell recognised, by name, if anyone."""


@dataclass(frozen=True)
class _Delivery:
    user: ObjectId
    channel: str
    status: Status
    reason: str


async def send_alert(r: Resources, alert: Alert) -> None:
    """Pushes `alert` to everyone who wants it, and logs every attempt."""
    preference = PREFERENCE.get(alert.kind)
    if preference is None:
        return
    # Decisions about the event, made once: neither is logged per person.
    if now() - alert.at > STALE_AFTER:
        return
    if alert.kind == "motion" and not await _claim_motion_window(r, alert.doorbell_id):
        return

    wanting = await doorbells.people_wanting(r.db, alert.doorbell_id, preference)
    here = await accounts.still_here(r.db, wanting)
    recipients = [user for user in wanting if user in here]
    if not recipients:
        return

    subscriptions = Subscriptions(r.db)
    by_person = await subscriptions.of_people(recipients)
    push = r.per_app(web_push)
    deliveries = [
        *await _push(alert, recipients, by_person, push, subscriptions),
        # Email is still Node's stub: nothing sends it, and every delivery says so.
        *(_Delivery(user, "email", "skipped", EMAIL_NOT_SET_UP) for user in recipients),
    ]
    at = now()
    await r.db["notificationdeliveries"].insert_many(
        [
            {
                "user": delivery.user,
                "device": alert.doorbell_id,
                "event": alert.event_id,
                "channel": delivery.channel,
                "status": delivery.status,
                "reason": delivery.reason,
                "__v": 0,
                "createdAt": at,
                "updatedAt": at,
            }
            for delivery in deliveries
        ],
        ordered=False,
    )


async def _claim_motion_window(r: Resources, doorbell_id: ObjectId) -> bool:
    """Takes this doorbell's motion window, or finds it taken. One conditional
    write, so two motion alerts at once can't both win."""
    at = now()
    claimed = await r.db["devices"].update_one(
        {
            "_id": doorbell_id,
            "$or": [{"motionAlertedAt": None}, {"motionAlertedAt": {"$lte": at - MOTION_COOLDOWN}}],
        },
        {"$set": {"motionAlertedAt": at, "updatedAt": at}},
    )
    return claimed.modified_count == 1


def _copy(alert: Alert) -> tuple[str, str]:
    """The notification's title and body, in Node's words."""
    where = alert.doorbell_name
    if alert.visitor:
        if alert.kind == "ring":
            return f"{alert.visitor} rang the bell", f"At {where}"
        return f"{alert.visitor} is at the door", f"At {where}"
    if alert.kind == "ring":
        return "Someone rang the bell", f"Someone is at {where}"
    return "Motion detected", f"Movement at {where}"


async def _push(
    alert: Alert,
    recipients: Sequence[ObjectId],
    by_person: dict[ObjectId, list[Subscription]],
    push: WebPush | None,
    subscriptions: Subscriptions,
) -> list[_Delivery]:
    """One push to each of everyone's subscriptions; one delivery per person
    (sent if any of their browsers got it)."""
    if push is None:
        return [_Delivery(user, "webPush", "skipped", WEBPUSH_NOT_SET_UP) for user in recipients]

    title, body = _copy(alert)
    # What the service worker shows, and nothing more.
    message: dict[str, Any] = {
        "title": title,
        "body": body,
        "url": f"/devices/{alert.doorbell_id}/activity",
        # A second ring replaces the first on the lock screen (and alerts
        # again) instead of stacking.
        "tag": f"{alert.kind}-{alert.doorbell_id}",
        "timestamp": int(alert.at.timestamp() * 1000),
    }
    # A ring is someone waiting at the door: the push services may wake a
    # phone from power saving for it. Motion can wait for the next wake.
    urgency: Literal["high", "normal"] = "high" if alert.kind == "ring" else "normal"

    jobs = [(user, sub) for user in recipients for sub in by_person.get(user, [])]
    outcomes: list[Outcome] = []
    for start in range(0, len(jobs), CONCURRENCY):
        batch = jobs[start : start + CONCURRENCY]
        outcomes += await asyncio.gather(
            *(
                push.send(
                    endpoint=sub.endpoint, p256dh=sub.p256dh, auth=sub.auth, message=message, urgency=urgency
                )
                for _, sub in batch
            )
        )

    try:
        await subscriptions.record(
            delivered=[sub.id for (_, sub), outcome in zip(jobs, outcomes, strict=True) if outcome.ok],
            gone=[sub.id for (_, sub), outcome in zip(jobs, outcomes, strict=True) if outcome.gone],
        )
    except Exception as error:  # logged; the deliveries still are, as in Node
        log.warning("Could not record push outcomes: %s", error)

    results: dict[ObjectId, list[Outcome]] = {}
    for (user, _), outcome in zip(jobs, outcomes, strict=True):
        results.setdefault(user, []).append(outcome)
    deliveries: list[_Delivery] = []
    for user in recipients:
        theirs = results.get(user, [])
        if not theirs:
            deliveries.append(_Delivery(user, "webPush", "skipped", NO_SUBSCRIPTION))
        elif any(outcome.ok for outcome in theirs):
            failed = sum(1 for outcome in theirs if not outcome.ok)
            reason = f"{failed} of {len(theirs)} subscriptions failed" if failed else ""
            deliveries.append(_Delivery(user, "webPush", "sent", reason))
        else:
            deliveries.append(_Delivery(user, "webPush", "failed", theirs[0].reason))
    return deliveries
