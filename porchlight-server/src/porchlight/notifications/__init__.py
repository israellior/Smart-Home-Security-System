"""Notifications: browser push. The public key, each browser's
subscription and the test notification (Node's /api/push), moved first, on
2026-12-20. Pushing an alert moved with Events (2026-12-25) for the events
this server stores: one raised in the app, a clip confirmed before its alert,
a kind raised by a confirm; and with module 8, the alerts the doorbells send
through IoT Core, pushed from the worker (the inbox reader stores them).
Signing out everywhere and deleting an account end a person's
subscriptions (`forget_person`, module 7).

Other modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.notifications._alerts import Alert, send_alert
from porchlight.notifications._routes import router, web_push
from porchlight.notifications._subscriptions import Subscriptions
from porchlight.shared.database import ensure_index
from porchlight.shared.resources import Document, Resources


async def start(r: Resources) -> None:
    """Run once when the api starts. Builds the push sender now rather than
    on the first request, so a key pair that doesn't match stops the server
    at once (and a deploy rolls back) instead of failing on the first test.
    And the indexes, as Node's Mongoose made them: the subscriptions', and
    the delivery log's (newest first per person, gone after 30 days)."""
    r.per_app(web_push)
    await Subscriptions(r.db).prepare()
    deliveries = r.db["notificationdeliveries"]
    await ensure_index(deliveries, [("user", 1), ("createdAt", -1)], name="user_1_createdAt_-1")
    await ensure_index(
        deliveries, [("createdAt", 1)], name="createdAt_1", expireAfterSeconds=30 * 24 * 60 * 60
    )


async def forget_person(db: AsyncDatabase[Document], user_id: ObjectId) -> None:
    """No browser of theirs gets another alert."""
    await Subscriptions(db).delete_all(user_id)


__all__ = ["Alert", "forget_person", "router", "send_alert", "start"]
