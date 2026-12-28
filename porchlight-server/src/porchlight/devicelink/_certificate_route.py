"""A doorbell asking for its IoT Core certificate, with Node's answers word
for word (controllers/certificateController.js, module 8):

    POST /api/devices/{deviceId}/iot-certificate   its own signing request in;
                                                   the certificate and where to connect out

Behind its credential, which must name the doorbell in the path, so a
doorbell can only ever be issued its own. The answers its bridge acts on:

    200  {certificate, endpoint}   connect with it
    400  the request is malformed  a bug on the doorbell; asking again won't help
    401  the credential is gone    deleted or minted again: for good
    429  Retry-After               one was issued moments ago
    503                            ours, and may pass: ask again later

Here rather than in Doorbells, which issues it, because the certificate is
also what reaches the doorbell's live video, whose channel and stream Live
view then makes, after the answer: the doorbell is waiting on its
certificate, and a channel not made here is made at its first live view.
"""

import logging
from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, HTTPException

from porchlight import doorbells, liveview
from porchlight.doorbells import Doorbell, DoorbellInPath, Identities
from porchlight.liveview import Video
from porchlight.shared.resources import Resources, resources

log = logging.getLogger(__name__)

UNAVAILABLE = "A certificate cannot be issued right now; ask again later"

router = APIRouter()

JsonBody = Annotated[Any, Body()]


@router.post("/api/devices/{device_id}/iot-certificate")
async def iot_certificate(
    doorbell: DoorbellInPath,
    r: Annotated[Resources, Depends(resources)],
    identities: Annotated[Identities, Depends(doorbells.identities)],
    video: Annotated[Video, Depends(liveview.video)],
    body: JsonBody = None,
) -> dict[str, str]:
    csr = cast(dict[str, object], body).get("csr") if isinstance(body, dict) else None
    try:
        device = await doorbells.document(r.db, doorbell.id)
        if device is None:
            raise RuntimeError("the doorbell went while it asked")
        issued = await doorbells.issue_certificate(r, identities, device, csr)
    except doorbells.CertificateRefused as refused:
        headers = {"Retry-After": str(refused.retry_after)} if refused.retry_after else None
        raise HTTPException(status_code=refused.status, detail=refused.message, headers=headers) from None
    except Exception as error:  # ours, and may pass: the doorbell asks again later
        log.error("IoT: no certificate for %s: %s %s", doorbell.device_id, type(error).__name__, error)
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None

    if issued.needs_video and doorbell.device_id:
        r.background.start(_prepare_video(r, video, doorbell), what=f"KVS for {doorbell.device_id}")
    return {"certificate": issued.certificate, "endpoint": issued.endpoint}


async def _prepare_video(r: Resources, video: Video, doorbell: Doorbell) -> None:
    if doorbell.device_id is None:
        return
    made = await liveview.prepare_video(r, video, doorbell.device_id)
    if made is not None:
        await doorbells.video_made(r.db, doorbell.id, made)
