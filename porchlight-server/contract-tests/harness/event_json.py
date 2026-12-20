"""What an event (a row in Activity) looks like to the app.

As with doorbells, the contract is the fields the app reads (checked in its
source on 2026-12-14), not everything Node stores. `clip` is there only when
the clip is playable, `meta` only when it says something (a recording's
`recordedBy`), and `visitor` only when the doorbell recognised someone.
"""

from datetime import datetime, timedelta
from typing import Any

APP_READS = ("_id", "eventId", "type", "at", "receivedAt", "savedAt", "savedBy", "expiresAt")
"""Present on every event, even when null."""

CLIP_READS = ("durationMs", "partial", "bytes")
"""What the app reads from an event's `clip`."""

WEEK = timedelta(days=7)
"""How long an unsaved event is kept, counted from when it arrived."""


def check_shape(event: dict[str, Any]) -> None:
    """The fields the app reads are there."""
    missing = [name for name in APP_READS if name not in event]
    assert not missing, f"the app reads {missing}, which aren't there"
    if "clip" in event:
        missing = [name for name in CLIP_READS if name not in event["clip"]]
        assert not missing, f"the app reads clip.{missing}, which aren't there"


def when(value: str) -> datetime:
    """A time the server sent."""
    return datetime.fromisoformat(value)
