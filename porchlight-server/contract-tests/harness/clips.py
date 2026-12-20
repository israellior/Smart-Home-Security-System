"""A doorbell's clips and alerts, sent the way the doorbell sends them.

Three steps, as upload-clip.py takes them: ask for a grant with the size,
PUT the bytes straight to the bucket, then confirm with what happened. The
confirm is also how an alert reaches the server on the bench: it files the
event when the alert itself hasn't arrived (the doorbell's other way in,
IoT Core, isn't on the bench).
"""

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from harness.api import api, expect
from harness.doorbells import Doorbell


def new_event_id() -> str:
    return str(uuid.uuid4())


def fake_clip(size: int = 1024) -> bytes:
    return secrets.token_bytes(size)


def ago(**delta: float) -> datetime:
    """A moment this long ago, to the millisecond, as the server keeps times."""
    moment = datetime.now(UTC) - timedelta(**delta)
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def iso(moment: datetime) -> str:
    """As the doorbell writes a time: UTC, milliseconds, a Z."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ask_for_a_grant(doorbell: Doorbell, event_id: str, body: dict[str, Any] | None) -> httpx.Response:
    """Step 1. Without a body, as releases from before the size was sent ask."""
    path = f"/api/clips/{event_id}/upload-url"
    return api(doorbell).post(path) if body is None else api(doorbell).post(path, json=body)


def put(grant: dict[str, Any], clip: bytes) -> int:
    """Step 2. What the doorbell's urllib does: a plain PUT with exactly the headers the grant names."""
    return httpx.put(grant["url"], content=clip, headers=grant["headers"], timeout=30.0).status_code


def confirm(doorbell: Doorbell, event_id: str, body: dict[str, Any]) -> httpx.Response:
    """Step 3."""
    return api(doorbell).post(f"/api/clips/{event_id}/confirm", json=body)


def report(
    kind: str | None = "motion",
    *,
    at: datetime | None = None,
    size: int | None = None,
    duration_ms: int = 15000,
    partial: bool = False,
) -> dict[str, Any]:
    """A confirm's body: what happened, when, and the clip's length and size. None leaves a field out."""
    body: dict[str, Any] = {"at": iso(at or datetime.now(UTC)), "durationMs": duration_ms, "partial": partial}
    if kind is not None:
        body["kind"] = kind
    if size is not None:
        body["bytes"] = size
    return body


def upload(doorbell: Doorbell, event_id: str, clip: bytes) -> None:
    """Steps 1 and 2."""
    grant = expect(ask_for_a_grant(doorbell, event_id, {"bytes": len(clip)}), 201)
    assert 200 <= put(grant, clip) < 300


def alert(
    doorbell: Doorbell,
    kind: str = "motion",
    *,
    at: datetime | None = None,
    event_id: str | None = None,
    clip: bytes | None = None,
    partial: bool = False,
) -> str:
    """What a doorbell does when its sensor fires: upload the clip, then
    confirm it with what happened. Returns the event's id.

    Given the id of an event whose clip is already up, it only confirms
    again, as a doorbell does when a motion turns out to be a ring.
    """
    if event_id is None:
        event_id = new_event_id()
        clip = clip if clip is not None else fake_clip()
        upload(doorbell, event_id, clip)
    size = len(clip) if clip is not None else None
    expect(confirm(doorbell, event_id, report(kind, at=at, size=size, partial=partial)), 204)
    return event_id
