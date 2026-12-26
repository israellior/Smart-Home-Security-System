"""Events' routes, with Node's answers word for word (controllers/
eventController.js and clipController.js):

    GET    /api/devices/{device}/events                    Activity, a page at a time
    POST   /api/devices/{device}/events                    an event raised in the app
    PUT    /api/devices/{device}/events/{event}/saved      keep a row past the week
    DELETE /api/devices/{device}/events/{event}/saved      stop keeping it
    GET    /api/devices/{device}/events/{event}/clip       a link to play its clip
    POST   /api/clips/{event}/upload-url                   the doorbell: a grant to upload
    POST   /api/clips/{event}/confirm                      the doorbell: it's uploaded

The first five are for a doorbell's people; the last two for the doorbell,
by its credential (the eventId alone names the clip: the credential says
which doorbell). A 2xx on the confirm, not the upload, is what lets the
doorbell delete its copy, so anything else must mean "keep it".
"""

import logging
import uuid
from typing import Annotated, Any, cast

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response

from porchlight import accounts
from porchlight.doorbells import CallingDoorbell, Member, MemberOf
from porchlight.events._bucket import ClipBucket, s3_clip_bucket
from porchlight.events._clips import Clips
from porchlight.events._events import FILTERS, RETENTION, Events, as_json, decode_cursor, encode_cursor
from porchlight.events._ingest import CREATED, REJECTED, ingest
from porchlight.events._visitors import visitor_names
from porchlight.shared.database import MISSING, js_length, js_parse_int, js_string, js_time, js_truthy, now
from porchlight.shared.resources import Document, Resources, resources

log = logging.getLogger(__name__)

NO_STORAGE = "Clip storage is not configured on this server"
BAD_EVENT_ID = "eventId must be a non-empty string"
BAD_SIZE = "`bytes` must be a positive integer"
INVALID_CURSOR = "Invalid cursor"
NO_SUCH_EVENT = "No such event on this doorbell"
NO_CLIP = "No clip for that event"
NOT_UPLOADED = "No uploaded clip found - start again at step 1"

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
MAX_EVENT_ID = 128
MAX_CLIP_BYTES = 100 * 1024 * 1024
"""The browser recording's cap: far above a doorbell's clip (a few MB), far
below anything that would be trouble to hold."""
TOO_BIG = f"A clip can be at most {MAX_CLIP_BYTES} bytes"

router = APIRouter()

JsonBody = Annotated[Any, Body()]
TheResources = Annotated[Resources, Depends(resources)]


def _s3_clip_bucket(r: Resources) -> ClipBucket | None:
    return s3_clip_bucket(r.settings)


def made_bucket(r: Resources) -> ClipBucket | None:
    """The bucket's clips, made once per app (per_app keys on the function,
    so it must be the same one each time); None without a bucket."""
    return r.per_app(_s3_clip_bucket)


async def bucket(r: TheResources) -> ClipBucket | None:
    """For a route. Async, so it runs on the event loop and never in two
    threads at once; the client itself is made when the api starts."""
    return made_bucket(r)


TheBucket = Annotated[ClipBucket | None, Depends(bucket)]


def _fields(body: object) -> dict[str, Any]:
    """The JSON body's fields; {} for anything but an object, as Express gives."""
    return cast(dict[str, Any], body) if isinstance(body, dict) else {}


def _query(request: Request, name: str) -> str | None:
    """A query parameter as Express reads it: given twice, its values joined by commas."""
    values = request.query_params.getlist(name)
    return ",".join(values) if values else None


# A doorbell's people.


@router.get("/api/devices/{device}/events")
async def list_events(member: MemberOf, r: TheResources, request: Request) -> dict[str, object]:
    """Newest first by when it happened, so an alert held through an outage
    slots into the evening it belongs to. Paged by cursor, not skip: page
    1000 costs what page 1 does."""
    requested = js_parse_int(_query(request, "limit"))
    limit = min(DEFAULT_LIMIT if requested is None else max(requested, 1), MAX_LIMIT)

    filter_name = _query(request, "filter") or "all"
    if filter_name != "all" and filter_name not in FILTERS:
        raise HTTPException(status_code=400, detail=f'Unknown filter "{filter_name}"')

    before = None
    before_text = _query(request, "before")
    if before_text:
        before = decode_cursor(before_text)
        if before is None:
            raise HTTPException(status_code=400, detail=INVALID_CURSOR)

    doorbell = member.doorbell.id
    # One row more than asked for says whether there's another page.
    rows = await Events(r.db).page(
        doorbell, filter_name=filter_name, before=before, limit=limit + 1, at=now()
    )
    more = len(rows) > limit
    rows = rows[:limit]

    clips = await Clips(r.db).stored(doorbell, [row["eventId"] for row in rows])
    shown: list[dict[str, Any]] = []
    for row in rows:
        event = as_json(row)
        clip = clips.get(row["eventId"])
        if clip is not None:
            # No URL: a link is short-lived, and a list loaded ten minutes ago
            # would hand out dead ones. The app asks when someone presses play.
            event["clip"] = {
                "durationMs": clip.get("durationMs"),
                "partial": clip.get("partial"),
                "bytes": clip.get("bytes"),
            }
        shown.append(event)
    await _with_visitors(r, doorbell, shown)
    return {
        "events": shown,
        "nextCursor": encode_cursor(rows[-1]) if more else None,
        "retentionMs": int(RETENTION.total_seconds() * 1000),
    }


async def _with_visitors(r: Resources, doorbell: ObjectId, events: list[dict[str, Any]]) -> None:
    for event, name in zip(events, await visitor_names(r.db, doorbell, events), strict=True):
        if name:
            event["visitor"] = name


@router.post("/api/devices/{device}/events")
async def create_event(
    member: MemberOf, r: TheResources, response: Response, body: JsonBody = None
) -> dict[str, object]:
    """The app's way in (and the tests'); a doorbell's alerts come through
    its link or its clip's confirm. Both meet in ingest. An eventId and a
    time are made up when the caller has none (left out or null), so every
    row has one; one that's there but wrong is told."""
    fields = _fields(body)
    event_id = fields.get("eventId")
    at = fields.get("at")
    result = await ingest(
        r,
        member.doorbell,
        event_id=str(uuid.uuid4()) if event_id is None else event_id,
        kind=fields.get("type", MISSING),
        at=now() if at is None else at,
        meta=fields.get("meta", MISSING),
    )
    if result.outcome == REJECTED:
        raise HTTPException(status_code=400, detail=result.reason)
    # 201 only when a row appeared: a retry or an upgrade created nothing.
    response.status_code = 201 if result.outcome == CREATED else 200
    return {"event": as_json(result.event or {}), "outcome": result.outcome}


@router.put("/api/devices/{device}/events/{event_id}/saved")
async def save_event(member: MemberOf, event_id: str, r: TheResources) -> dict[str, object]:
    return await _set_saved(member, event_id, r, saved=True)


@router.delete("/api/devices/{device}/events/{event_id}/saved")
async def unsave_event(member: MemberOf, event_id: str, r: TheResources) -> dict[str, object]:
    return await _set_saved(member, event_id, r, saved=False)


async def _set_saved(member: Member, event_id: str, r: Resources, *, saved: bool) -> dict[str, object]:
    """Keeps a row past the week, for everyone on the doorbell, or stops.
    Both ways idempotent: saving again keeps the first saver. Unsaving a
    row older than a week makes it due at once (the app asks first)."""
    doorbell = member.doorbell.id
    saved_by: Document | None = None
    if saved:
        # A snapshot of the name, so the row still says who after they leave.
        saved_by = {"id": str(member.user_id), "name": await accounts.name_of(r.db, member.user_id)}
    events = Events(r.db)
    changed = await events.set_saved(doorbell, event_id, saved_by, now())
    event = changed or await events.find(doorbell, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=NO_SUCH_EVENT)
    shown = as_json(event)
    await _with_visitors(r, doorbell, [shown])
    if changed is not None:
        await r.news.tell(doorbell, {"type": "event-saved", "event": shown})
    return {"event": shown}


@router.get("/api/devices/{device}/events/{event_id}/clip")
async def clip_link(member: MemberOf, event_id: str, r: TheResources, clips: TheBucket) -> dict[str, object]:
    """A short-lived link: the browser fetches from the bucket, and this
    server stays out of the path of recorded video as of live."""
    if clips is None:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    clip = await Clips(r.db).find_stored(member.doorbell.id, event_id)
    if clip is None:
        raise HTTPException(status_code=404, detail=NO_CLIP)
    link = await clips.playback(member.doorbell.device_id or "undefined", event_id, at=now())
    return {
        "url": link.url,
        "expiresAt": js_time(link.expires_at),
        "durationMs": clip.get("durationMs"),
        "partial": clip.get("partial"),
        "bytes": clip.get("bytes"),
    }


# The doorbell.


def _check_event_id(event_id: str) -> None:
    if not event_id or js_length(event_id) > MAX_EVENT_ID:
        raise HTTPException(status_code=400, detail=BAD_EVENT_ID)


@router.post("/api/clips/{event_id}/upload-url", status_code=201)
async def upload_grant(
    event_id: str, doorbell: CallingDoorbell, r: TheResources, clips: TheBucket, body: JsonBody = None
) -> dict[str, object]:
    """Step 1: somewhere to put the clip. `bytes`, the file's size, makes the
    grant good for exactly that file (doorbells send it; a grant without it
    is still given, for any that don't). An eventId never seen is normal:
    the clip may well come before its alert."""
    if clips is None:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    _check_event_id(event_id)
    size_given = _fields(body).get("bytes", MISSING)
    size: int | None = None
    if size_given is not MISSING:
        size = _whole_number(size_given)
        if size is None or size <= 0:
            raise HTTPException(status_code=400, detail=BAD_SIZE)
        if size > MAX_CLIP_BYTES:
            raise HTTPException(status_code=400, detail=TOO_BIG)

    at = now()
    # Binds this eventId to this doorbell on first use; again, the same one.
    clip = await Clips(r.db).bind(doorbell.id, event_id, at)
    grant = await clips.upload_grant(doorbell.device_id or "undefined", event_id, size, at=at)
    return {
        "url": grant.url,
        "method": grant.method,
        "headers": grant.headers,
        "expiresAt": js_time(grant.expires_at),
        "status": clip.get("status"),
    }


@router.post("/api/clips/{event_id}/confirm", status_code=204)
async def confirm_upload(
    event_id: str, doorbell: CallingDoorbell, r: TheResources, clips: TheBucket, body: JsonBody = None
) -> None:
    """Step 3: the clip is up, with what happened. Repeatable: a doorbell that
    crashed after uploading confirms again, and a motion that turned out to be
    a ring is confirmed again with no new upload behind it."""
    if clips is None:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    _check_event_id(event_id)
    fields = _fields(body)
    device_id = doorbell.device_id or "undefined"

    # The body's deviceId is the doorbell's own logging, and decides nothing:
    # the credential says who's calling.
    claimed = fields.get("deviceId")
    if claimed and claimed != doorbell.device_id:
        log.warning(
            "Clip confirm from %s carried deviceId %r - ignoring, credential wins", device_id, claimed
        )

    # The object must really be there. Two places, because a confirm again
    # finds it already moved out of pending/.
    pending = await clips.uploaded_size(device_id, event_id)
    actual = pending if pending is not None else await clips.stored_size(device_id, event_id)
    if actual is None:
        raise HTTPException(status_code=409, detail=NOT_UPLOADED)
    said = fields.get("bytes")
    if isinstance(said, int | float) and not isinstance(said, bool) and said != actual:
        # A truncated upload can still get a 2xx from the bucket.
        raise HTTPException(
            status_code=409, detail=f"Uploaded {actual} bytes but confirm says {js_string(said)} - re-upload"
        )

    # The same rules as an alert, so a late motion can't pull a ring back
    # down; and it makes the event if the clip came first.
    result = await ingest(
        r, doorbell, event_id=event_id, kind=fields.get("kind", MISSING), at=fields.get("at", MISSING)
    )
    if result.outcome == REJECTED:
        raise HTTPException(status_code=400, detail=result.reason)

    if pending is not None:
        await clips.promote(device_id, event_id)

    # Only what this confirm says: one sent again with only what changed
    # must not erase a `partial` the first was explicit about.
    stored_fields: Document = {"status": "stored", "bytes": actual, "confirmedAt": now()}
    duration = fields.get("durationMs", MISSING)
    if isinstance(duration, int | float) and not isinstance(duration, bool):
        stored_fields["durationMs"] = _js_stored_number(duration)
    partial = fields.get("partial", MISSING)
    if partial is not MISSING:
        stored_fields["partial"] = js_truthy(partial)
    stored = await Clips(r.db).store(doorbell.id, event_id, stored_fields, now())

    # Whoever is watching this alert say "clip on the way" stops waiting now.
    # From the stored row: a confirm again carries only what changed.
    await r.news.tell(
        doorbell.id,
        {
            "type": "clip",
            "eventId": event_id,
            "clip": {
                "durationMs": stored.get("durationMs"),
                "partial": stored.get("partial"),
                "bytes": stored.get("bytes"),
            },
        },
    )


def _whole_number(value: object) -> int | None:
    """A JSON number that is whole, as Number.isInteger sees it: 1000.0 is
    1000, and true is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _js_stored_number(value: float) -> int | float:
    """As Node's driver stores a number: a whole one as an integer."""
    return int(value) if isinstance(value, float) and value.is_integer() and abs(value) < 2**53 else value
