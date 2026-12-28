"""A doorbell as the app is sent it: Node's toJSON (models/Device.js) and
deviceForMember (deviceController.js).

The whole document as Mongoose reads it, less the three things never sent
(the credential's hash and the claim code's hash are secrets even hashed),
with its status worked out, and then what's particular to the person asking:
their notification settings, their role, how far they've seen, and the share
code only if they own it.
"""

from datetime import UTC, datetime
from typing import cast

from porchlight.doorbells._doorbells import NOTIFICATIONS, as_read
from porchlight.shared.database import js_json, js_truthy
from porchlight.shared.resources import Document

NEVER_SENT = ("__v", "credentialHash", "claimCodeHash")

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def status(read: Document) -> str:
    """Node's deviceStatus: no hardware yet, online, offline, or never heard from."""
    if not js_truthy(read.get("deviceId")):
        return "unprovisioned"
    if js_truthy(read.get("connected")):
        return "online"
    return "offline" if js_truthy(read.get("lastContactAt")) else "never-connected"


def role_of(membership: Document) -> str:
    """The person's role on it: owner, or member (the model's default)."""
    return membership.get("role", "member")


def watermark(membership: Document) -> datetime:
    """How far this person has seen the doorbell's activity: their mark, or
    when they joined, or (for a membership from before either) the start of
    time. Alerts after it are new to them."""
    return membership.get("lastSeenAt") or membership.get("createdAt") or EPOCH


def for_member(device: Document, membership: Document) -> dict[str, object]:
    """The doorbell as this person is sent it, ready for JSON."""
    read = as_read(device)
    shown: Document = {key: value for key, value in read.items() if key not in NEVER_SENT}
    shown["status"] = status(read)
    role = role_of(membership)
    if role != "owner":
        shown.pop("shareCode", None)
    for key, default in NOTIFICATIONS.items():
        shown[key] = membership.get(key, default)
    shown["role"] = role
    shown["lastSeenAt"] = watermark(membership)
    shown["provisioned"] = js_truthy(read.get("credentialHash"))
    return cast(dict[str, object], js_json(shown))
