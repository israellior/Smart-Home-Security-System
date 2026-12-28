"""What the doorbell says about its software, through the inbox: Node's
services/updates/index.js, onDeviceHello and handleUpdateStatus (module 8).

The doorbell does the dangerous part on its own and has proven it can:
RAUC writes the slot it isn't running, U-Boot boots it on trial, and
porchlight-health marks it bad and falls back if porchlightd isn't steady
within five minutes. This side reads the outcome from what the doorbell
reports while it works, and from its hello when it comes back.
"""

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from porchlight.doorbells import Doorbell
from porchlight.shared.database import js_finite, js_length, js_slice, js_string, now
from porchlight.shared.resources import Resources
from porchlight.updates._rollout import IN_FLIGHT, Rollout, software_frame

log = logging.getLogger(__name__)

REPORTED_STATES = ("downloading", "installing", "rebooting", "failed")
"""What the doorbell says while it works. Trial, done and rolled-back are
this side's to decide."""

DID_NOT_INSTALL = "The update did not install"
"""Why, when the doorbell said it failed and not why."""

MAX_ERROR = 300
MAX_SETUP_SSID = 32


async def hello(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any], said_at: datetime) -> bool:
    """Every hello: what the doorbell runs now, and what that says about the
    update it was last sent. Coming back on the new version isn't yet
    success (the slot is on trial and may still be abandoned), so that is
    `trial`, and the round makes it `done` once the window has passed.
    Coming back on anything else after the reboot, or during the trial, is
    the rollback, and that release isn't offered on its own again.

    Only a hello newer than the last one stored counts. Whether it did: an
    older one says nothing new about faces either."""
    given = frame.get("version")
    version = given if isinstance(given, str) and given else None
    setup = frame.get("setupSsid")
    setup_ssid = setup if isinstance(setup, str) and setup and js_length(setup) <= MAX_SETUP_SSID else None
    rollout = Rollout(r.db)
    fresh = await rollout.firmware_reported(
        doorbell.id,
        firmware={
            "version": version,
            "updater": frame.get("updater") is True,
            "wifi": frame.get("wifi") is True,
            "kvsCall": frame.get("kvsCall") is True,
            "reportedAt": said_at,
        },
        setup_ssid=setup_ssid,
        said_at=said_at,
    )
    if fresh is None:
        return False

    update = fresh.update or {}
    state, updating = update.get("state"), update.get("version")
    result = fresh
    if update and version == updating and state in IN_FLIGHT:
        result = await rollout.set_state(
            doorbell.id, "trial", at=now(), only_if={"update.state": state, "update.version": updating}
        )
        log.info("Update: %s is running %s, on trial", fresh.device_id, version)
    elif update and version != updating and state in ("rebooting", "trial"):
        result = await rollout.set_state(
            doorbell.id,
            "rolled-back",
            at=now(),
            error=f"Went back to {version or 'the factory version'}",
            failed_version=str(updating),
            only_if={"update.state": state, "update.version": updating},
        )
        log.info("Update: %s rolled back from %s to %s", fresh.device_id, updating, js_string(version))
    if result is not None:
        await r.news.tell(doorbell.id, software_frame(result))
    return True


async def reported(r: Resources, doorbell: Doorbell, frame: Mapping[str, Any], said_at: datetime) -> None:
    """The doorbell's own reports while it works: downloading (with
    progress), installing, rebooting, or failed with a reason. `said_at` is
    when it said it (Rollout.reported orders them by it)."""
    state, version = frame.get("state"), frame.get("version")
    if not isinstance(state, str) or state not in REPORTED_STATES or not isinstance(version, str):
        return
    given = frame.get("progress")
    progress = max(0, min(1, given)) if js_finite(given) else None
    said = frame.get("error")
    error = js_slice(said, MAX_ERROR) if isinstance(said, str) else None
    updated = await Rollout(r.db).reported(
        doorbell.id,
        state=state,
        version=version,
        progress=progress,
        error=(error or DID_NOT_INSTALL) if state == "failed" else None,
        said_at=said_at,
    )
    if updated is None:
        return
    # Not every percent of a download: the screens show those.
    if state != "downloading" or progress is None:
        log.info("Update: %s %s %s%s", doorbell.device_id, state, version, f" - {error}" if error else "")
    await r.news.tell(doorbell.id, software_frame(updated))
