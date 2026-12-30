"""Live view's routes, with Node's answers word for word (controllers/
mediaController.js, and the recording turn from recordingController.js):

    POST   /api/devices/{device}/live     the way in to the doorbell's call
    POST   /api/devices/{device}/talk     take the microphone
    DELETE /api/devices/{device}/talk     give it up
    POST   /api/devices/{device}/record   be the one recording
    DELETE /api/devices/{device}/record   stop being

All for a doorbell's people only, so this can only ever sign a viewer in to
a doorbell the caller belongs to. That and a two-minute URL are what make
"removing someone revokes their access at once" true: they can't get
another, and removing them ends the session they had.

This server hands out the way in and decides who may speak. It carries no
media: the doorbell joins its own channel, AWS's storage session copies its
picture out to up to three viewers, and this server signs each viewer's URL
and joins it to the session (_video.py, _calls.py).
"""

import logging
from collections.abc import Mapping
from typing import Annotated, Any, cast

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from porchlight import accounts, doorbells
from porchlight.doorbells import MemberOf
from porchlight.liveview import _calls, _turns
from porchlight.liveview._sessions import MAX_VIEWERS, TOO_MANY, TooManyViewers
from porchlight.liveview._video import Video, gone, is_client_id, new_client_id, video
from porchlight.shared.database import js_time
from porchlight.shared.resources import Document, Resources, resources
from porchlight.shared.settings import Settings

log = logging.getLogger(__name__)

NOT_FOUND = "Device not found"
NO_HARDWARE = "No hardware is provisioned for this doorbell yet"
NOT_CONFIGURED = "Live video is not configured on this server"
NEEDS_UPDATE = "This doorbell needs a software update before it can show live video"
NO_CHANNEL = "Live video could not be set up for this doorbell. Try again in a moment."
NOT_STARTED = "Live video could not be started. Try again in a moment."
OPEN_AGAIN = "Leave the live view and open it again to talk"

router = APIRouter()

JsonBody = Annotated[Any, Body()]
TheResources = Annotated[Resources, Depends(resources)]
TheVideo = Annotated[Video, Depends(video)]


def _fields(body: object) -> dict[str, Any]:
    """The JSON body's fields; {} for anything but an object, as Express gives."""
    return cast(dict[str, Any], body) if isinstance(body, dict) else {}


def can_call(settings: Settings, document: Mapping[str, Any]) -> bool:
    """Whether a doorbell can take a live call: KVS is set up here, and its
    hello said it runs porchlight-call (`kvsCall`). One on a release from
    before KVS never says so, and its viewer is told it needs an update."""
    firmware = document.get("firmware")
    return (
        settings.video_configured
        and isinstance(firmware, dict)
        and cast(Document, firmware).get("kvsCall") is True
    )


async def channel_of(r: Resources, kvs: Video, document: Mapping[str, Any]) -> str:
    """The doorbell's channel ARN, its channel and stream made first if it has
    none yet (certified before KVS, or the making failed when it was), and
    noted on the doorbell, so a warm call costs no lookup. Raises on what KVS
    says."""
    made = document.get("video")
    arn = cast(Document, made).get("channelArn") if isinstance(made, dict) else None
    if isinstance(arn, str) and arn:
        return arn
    created = await kvs.ensure(str(document.get("deviceId")))
    await doorbells.video_made(r.db, document["_id"], created)
    return created["channelArn"]


def _full() -> JSONResponse:
    return JSONResponse({"error": TOO_MANY, "full": True}, status_code=409)


@router.post("/api/devices/{device}/live")
async def live(caller: MemberOf, r: TheResources, kvs: TheVideo, body: JsonBody = None) -> object:
    """The way in to the doorbell's call: a viewer session, and what its
    browser needs to connect (a URL signed for two minutes under a client ID
    this server chose, and TURN servers). Opening the session asks the
    doorbell for its call; joining the viewer to it waits for the browser's
    `watching` and the doorbell's `live`.

    `clientId` in the body is the same viewer asking again for a fresh URL,
    because AWS closed its socket to the channel. It must be one of the
    caller's own sessions; anything else is a new one."""
    doorbell = caller.doorbell
    if not doorbell.device_id:
        raise HTTPException(status_code=409, detail=NO_HARDWARE)
    if not r.settings.video_configured:
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED)
    document = await doorbells.document(r.db, doorbell.id)
    if document is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    # A doorbell on a release from before KVS never said it can take these
    # calls; its nightly update brings it to one that can.
    if not can_call(r.settings, document):
        raise HTTPException(status_code=409, detail=NEEDS_UPDATE)

    try:
        channel_arn = await channel_of(r, kvs, document)
    except Exception as error:  # KVS's, and it may pass
        log.error("KVS: no channel for %s: %s %s", doorbell.device_id, type(error).__name__, error)
        raise HTTPException(status_code=503, detail=NO_CHANNEL) from error

    user = str(caller.user_id)
    asked = _fields(body).get("clientId")
    reissued = (
        asked
        if is_client_id(asked) and await _calls.change(r, doorbell.id, lambda c: c.reissue(asked, user))
        else None
    )
    # Refused before anything is signed, so a full call costs AWS nothing.
    if reissued is None:
        call = await _calls.read(r, doorbell.id)
        if call is not None and len(call.sessions) >= MAX_VIEWERS:
            return _full()

    client_id = reissued or new_client_id()
    try:
        grant = await kvs.grant(channel_arn, client_id)
    except Exception as error:  # KVS's
        log.error(
            "KVS: could not sign a viewer in to %s: %s %s", doorbell.device_id, type(error).__name__, error
        )
        # The channel the doorbell names is gone (deleted by hand, say):
        # forgotten, so the next try makes or finds the right one.
        if gone(error):
            await doorbells.video_gone(r.db, doorbell.id)
        raise HTTPException(status_code=503, detail=NOT_STARTED) from error

    if reissued is None:
        name = await accounts.name_of(r.db, caller.user_id) or "Someone"
        adoption = _calls.adoption(doorbell.device_id, channel_arn, None)
        try:
            await _calls.change(
                r,
                doorbell.id,
                lambda c: c.open(str(doorbell.id), adoption, client_id=client_id, user_id=user, name=name),
            )
        except TooManyViewers:
            # Somebody else took the last place while this was being signed.
            return _full()

    viewers, call_live = await _calls.viewers(r, doorbell.id)
    return {
        "via": "kvs",
        "clientId": client_id,
        "url": grant.url,
        "iceServers": grant.ice_servers,
        "expiresAt": js_time(grant.expires_at),
        # So the app can say "your doorbell is offline" instead of showing a
        # black rectangle. True promises nothing (IoT Core takes up to 45
        # seconds to notice a doorbell that lost power): the app waits for a
        # picture, never for this.
        "deviceOnline": doorbells.software_of(document).online,
        "callLive": call_live,
        "viewers": viewers,
        "talkingUserId": await _turns.who_is_talking(r, doorbell.id),
    }


async def _talk_session(r: Resources, doorbell: ObjectId, user: ObjectId, body: object) -> str | None:
    """Which of this person's sessions is pressing Talk (its client ID), or
    None if `identity` is none of theirs: only the browser knows which of a
    person's screens is pressing."""
    identity = _fields(body).get("identity")
    if is_client_id(identity) and await _calls.belongs_to(r, doorbell, identity, user):
        return identity
    return None


@router.post("/api/devices/{device}/talk")
async def take_talk(caller: MemberOf, r: TheResources, body: JsonBody = None) -> dict[str, object]:
    """Take the microphone: push-to-talk, last press wins (_turns.py)."""
    if not r.settings.video_configured:
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED)
    if not caller.doorbell.device_id:
        raise HTTPException(status_code=409, detail=NO_HARDWARE)
    # A session that has ended has no turn to take, and the honest fix for
    # that is opening the live view again.
    identity = await _talk_session(r, caller.doorbell.id, caller.user_id, body)
    if identity is None:
        raise HTTPException(status_code=400, detail=OPEN_AGAIN)
    again = await _turns.take_talk(r, caller.doorbell.id, caller.user_id, identity)
    return {"talkingUserId": str(caller.user_id), "alreadyHeld": again}


@router.delete("/api/devices/{device}/talk")
async def release_talk(caller: MemberOf, r: TheResources, body: JsonBody = None) -> dict[str, object]:
    """Only the holder can let go, so a late release from someone already
    cut off can't silence whoever took it from them. A session that has
    already ended is still the caller's to name: its turn went with it, and
    the release finds nothing."""
    if not r.settings.video_configured:
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED)
    asked = _fields(body).get("identity")
    released = await _turns.release_talk(
        r, caller.doorbell.id, caller.user_id, identity=asked if is_client_id(asked) else None
    )
    return {"released": released, "talkingUserId": await _turns.who_is_talking(r, caller.doorbell.id)}


@router.post("/api/devices/{device}/record")
async def take_recording(caller: MemberOf, r: TheResources) -> object:
    """Asking to be the one recording: any member may, one at a time. The
    browser doesn't start its recorder until this says yes, and lets go the
    moment it stops, before the upload, so the next person can start while
    the last recording is still on its way. 409 with the holder's name, so
    the button can say who has it."""
    name = await accounts.name_of(r.db, caller.user_id)
    taken, recorder = await _turns.take_recording(r, caller.doorbell.id, caller.user_id, name)
    if not taken:
        return JSONResponse(
            {"error": f"{recorder['name'] or 'Someone else'} is already recording", "recorder": recorder},
            status_code=409,
        )
    return {"recorder": recorder}


@router.delete("/api/devices/{device}/record")
async def release_recording(caller: MemberOf, r: TheResources) -> dict[str, object]:
    return {"released": await _turns.release_recording(r, caller.doorbell.id, caller.user_id)}
