"""What a doorbell may ask about itself, with Node's answers word for word
(controllers/hardwareController.js, module 8):

    GET /api/devices/{deviceId}/self   its own record, and the proof its credential works

The setup script calls it once the doorbell has joined a network: a 200
says the network reaches the server and the credential is good. Its name,
place and motion sensitivity, and nothing about the people who use it: a
doorbell bolted to someone's porch is the least physically secure thing in
this system, and has no reason to know who lives there.

Addressed by the doorbell's name on the hardware, not its database id, and
behind its credential, which must name the same doorbell (_access.py). Its
certificate (/iot-certificate) is the devicelink package's, since issuing
one also makes its live video's channel (Live view).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from porchlight.doorbells._access import INVALID_CREDENTIAL, DoorbellInPath
from porchlight.doorbells._doorbells import Doorbells, as_read
from porchlight.shared.database import js_json
from porchlight.shared.resources import Resources, resources

SELF_FIELDS = ("deviceId", "name", "location", "sensitivity", "provisionedAt", "lastContactAt")
"""The six fields, in Node's order."""

router = APIRouter()


@router.get("/api/devices/{device_id}/self")
async def own_record(
    doorbell: DoorbellInPath, r: Annotated[Resources, Depends(resources)]
) -> dict[str, object]:
    """Read after the credential check, so `lastContactAt` is the contact
    just noted, as Node's answer has it."""
    found = await Doorbells(r.db).document(doorbell.id)
    if found is None:
        # Deleted between the check and here: its credential is gone with it.
        raise HTTPException(status_code=401, detail=INVALID_CREDENTIAL)
    read = as_read(found)
    return {"device": {field: js_json(read.get(field)) for field in SELF_FIELDS}}
