"""Recordings made from the live view, by a member rather than the doorbell
(Node's controllers/recordingController.js, word for word; module 9).

The doorbell can't make these: while someone watches, its camera belongs to
the call, and a second encode beside the call's is more than the Pi has to
give. The viewer's browser already holds the picture, the doorbell's sound
and, while they talk, their own microphone, so it records and uploads, and
this server does what it does for the doorbell's clips: hands out a grant
for one object, then checks what arrived.

    1. POST /api/devices/{device}/recordings                  an eventId + a PUT grant
    2. PUT  <that url>                                         straight to the bucket
    3. POST /api/devices/{device}/recordings/{eventId}/confirm

Unlike a doorbell's clip, the recording is finished before step 1, so the
grant is for its exact size. And the event is made at step 3, not before: a
recording appears in Activity only once it is playable, so nobody is shown
a "saving" row for an upload a closed tab abandoned. Every member sees every
recording; nobody is notified and no unread count moves (ALERT_KINDS).

Who may record when is the recording turn's (Live view's); these routes
don't ask it, as Node's don't.
"""

import math
import uuid
from datetime import timedelta
from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, HTTPException

from porchlight import accounts
from porchlight.doorbells import MemberOf
from porchlight.events._clips import Clips
from porchlight.events._events import RANK, Events, as_json
from porchlight.events._routes import BAD_EVENT_ID, MAX_EVENT_ID, TheBucket, js_stored_number, whole_number
from porchlight.events._visitors import visitor_name
from porchlight.shared.database import js_length, js_time, now
from porchlight.shared.limits import RateLimits
from porchlight.shared.resources import Resources, resources

NO_STORAGE = "Recording storage is not configured on this server"
NO_HARDWARE = "No hardware is provisioned for this doorbell yet"
BAD_SIZE = "`bytes` must be a positive integer"
TOO_LARGE = "That recording is too large to save"
BAD_DURATION = "`durationMs` is missing or out of range"
TOO_MANY = "Too many recordings at once. Try again shortly."
NOT_STARTED = "No recording was started with that id"
NOT_UPLOADED = "The recording has not finished uploading"

MAX_DURATION_MS = 5 * 60 * 1000 + 5_000
"""The browser stops at five minutes on its own; the slack covers its clock
running a beat past the stop."""

MAX_BYTES = 100 * 1024 * 1024
"""Five minutes at the bitrate the browser asks for is about 40 MB. Well
above that, because a recorder's bitrate is a request rather than a promise,
and well below anything that would be trouble to hold."""

GRANTS = 30
GRANTS_WINDOW = timedelta(hours=1)
"""Per person, across doorbells: far beyond anyone pressing Record by hand,
and a ceiling on a script that isn't."""

router = APIRouter()

JsonBody = Annotated[Any, Body()]
TheResources = Annotated[Resources, Depends(resources)]


def _fields(body: object) -> dict[str, Any]:
    return cast(dict[str, Any], body) if isinstance(body, dict) else {}


@router.post("/api/devices/{device}/recordings", status_code=201)
async def start_recording(
    caller: MemberOf, r: TheResources, clips: TheBucket, body: JsonBody = None
) -> dict[str, object]:
    """Step 1: an eventId of our own, and a grant to upload exactly `bytes`."""
    if clips is None:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    doorbell = caller.doorbell
    if not doorbell.device_id:
        raise HTTPException(status_code=409, detail=NO_HARDWARE)

    fields = _fields(body)
    size = whole_number(fields.get("bytes"))
    if size is None or size <= 0:
        raise HTTPException(status_code=400, detail=BAD_SIZE)
    if size > MAX_BYTES:
        raise HTTPException(status_code=413, detail=TOO_LARGE)
    duration = fields.get("durationMs")
    if (
        isinstance(duration, bool)
        or not isinstance(duration, int | float)
        or not duration > 0
        or duration > MAX_DURATION_MS
    ):
        raise HTTPException(status_code=400, detail=BAD_DURATION)

    allowance = await RateLimits(r.db).consume(
        "recording:grant", str(caller.user_id), limit=GRANTS, window=GRANTS_WINDOW
    )
    if not allowance.allowed:
        wait = math.ceil(allowance.retry_after.total_seconds())
        raise HTTPException(status_code=429, detail=TOO_MANY, headers={"Retry-After": str(wait)})

    # Made here, never taken from the browser, so a recording can't be aimed
    # at a doorbell's eventId, and through it at the upgrade rule or at
    # someone else's clip.
    event_id = str(uuid.uuid4())
    at = now()
    # The size and length said now are checked at step 3. The size is also
    # signed into the grant, so the check there is a backstop, not the limit.
    await Clips(r.db).start_recording(
        doorbell.id, event_id, by=caller.user_id, size=size, duration=js_stored_number(duration), at=at
    )
    grant = await clips.upload_grant(doorbell.device_id, event_id, size, at=at)
    return {
        "eventId": event_id,
        "url": grant.url,
        "method": grant.method,
        "headers": grant.headers,
        "expiresAt": js_time(grant.expires_at),
    }


@router.post("/api/devices/{device}/recordings/{event_id}/confirm")
async def confirm_recording(
    caller: MemberOf, event_id: str, r: TheResources, clips: TheBucket
) -> dict[str, object]:
    """Step 3: the bytes are there, so the recording goes into Activity.

    Repeatable, as the doorbell's confirm is: a member whose confirm failed
    tries again. Each step is safe to repeat, in the order that leaves
    nothing half-shown if one fails: the object moved and the clip marked
    playable before the event exists, so the event appearing is the last
    thing that happens."""
    if clips is None:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    if not event_id or js_length(event_id) > MAX_EVENT_ID:
        raise HTTPException(status_code=400, detail=BAD_EVENT_ID)
    doorbell = caller.doorbell
    device_id = doorbell.device_id or "undefined"

    # `recordedBy` in the filter is the authorization: belonging got the
    # caller this far; this keeps them to the grant they were given.
    clip = await Clips(r.db).recording(doorbell.id, event_id, caller.user_id)
    if clip is None:
        raise HTTPException(status_code=404, detail=NOT_STARTED)

    pending = await clips.uploaded_size(device_id, event_id)
    actual = pending if pending is not None else await clips.stored_size(device_id, event_id)
    if actual is None:
        raise HTTPException(status_code=409, detail=NOT_UPLOADED)
    if actual != clip.get("bytes"):
        raise HTTPException(
            status_code=409,
            detail=f"Uploaded {actual} bytes but the recording is {clip.get('bytes')} - upload again",
        )
    if pending is not None:
        await clips.promote(device_id, event_id)

    stored = await Clips(r.db).recording_stored(clip, actual, now()) or clip

    # Server time throughout: the grant was asked for the moment recording
    # stopped, so its time less the length is when it started, without
    # trusting the clock of whichever phone recorded.
    duration = clip.get("durationMs")
    started = clip["createdAt"] - timedelta(milliseconds=duration if isinstance(duration, int | float) else 0)
    # A snapshot of the name, so the row still says who recorded it after
    # they leave the doorbell or their account is gone.
    name = await accounts.name_of(r.db, caller.user_id)
    upserted = await Events(r.db).upsert(
        device=doorbell.id,
        event_id=event_id,
        rank=RANK["live"],
        at=started,
        meta={"recordedBy": {"id": str(caller.user_id), "name": name}},
        received_at=now(),
    )
    clip_info = {
        "durationMs": stored.get("durationMs"),
        "partial": stored.get("partial"),
        "bytes": stored.get("bytes"),
    }

    # Onto the screens of everyone with Activity open: the same two frames a
    # doorbell's alert and its clip make. Not through ingest, where alerts
    # are sent from: nobody is told about this, it just appears.
    shown = as_json(upserted.event)
    visitor = await visitor_name(r.db, doorbell.id, upserted.event)
    if visitor:
        shown["visitor"] = visitor
    await r.news.tell(doorbell.id, {"type": "event", "event": shown})
    await r.news.tell(doorbell.id, {"type": "clip", "eventId": event_id, "clip": clip_info})
    return {"event": {**as_json(upserted.event), "clip": clip_info}}
