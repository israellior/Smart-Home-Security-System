"""What a doorbell looks like to the app.

Node answers with the whole stored document (minus its secrets) plus a few
fields worked out per person. Pinning all of it would make the Python server
copy Mongo's insides, such as iotCertificateId or video, which the app never
reads. So the contract is the fields the app does read (checked in its
source on 2026-12-08), and the ones that must never be sent. Anything else
may come or go.
"""

from typing import Any

APP_READS = (
    "_id", "name", "location", "role", "provisioned", "status",
    "lastContactAt", "firmware", "update", "failedVersion",
    "autoUpdate", "timeZone", "setupSsid", "claimedAt", "createdAt",
    "lastSeenAt", "notifMotion", "notifRing", "notifDaily",
)  # fmt: skip
"""Present on every doorbell, even when null."""

NEVER_SENT = ("credentialHash", "claimCodeHash", "claimCode", "credential")
"""Never sent. The credential's hash and the claim code's hash are secrets
even hashed; the claim code is short enough to matter."""


def check_shape(doorbell: dict[str, Any]) -> None:
    """The fields the app reads are there, and the secrets are not."""
    missing = [name for name in APP_READS if name not in doorbell]
    assert not missing, f"the app reads {missing}, which aren't there"
    sent = [name for name in NEVER_SENT if name in doorbell]
    assert not sent, f"{sent} must never be sent"
