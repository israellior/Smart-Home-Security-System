"""The update round, every five minutes in the worker: Node's
services/updates/index.js tick (module 8). It finishes trials that lasted
the window, gives up on updates gone quiet, and offers the latest release
to doorbells in their 3 a.m. hour.

Done by whichever copy holds the round's lease in Redis, so one round runs
every five minutes however many copies there are. Nothing is in memory:
every state is on the doorbell, so a round cut short by a deploy is picked
up by the next.

Asked of the database, not of who is connected here: it covers every
doorbell on IoT Core, and each offer is checked again in its write.
"""

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from porchlight.doorbells import Software, software_of
from porchlight.shared.database import now
from porchlight.shared.resources import Resources
from porchlight.updates._bundles import Bundles
from porchlight.updates._offer import offer
from porchlight.updates._releases import Release, Releases
from porchlight.updates._rollout import BUSY, IN_FLIGHT, Rollout, software_frame
from porchlight.updates._routes import made_bundles

log = logging.getLogger(__name__)

EVERY = timedelta(minutes=5)
FIRST_AFTER = timedelta(minutes=1)
LEASE = "update-round"
LEASE_LASTS = timedelta(minutes=4)
"""Under the period, so the next round's lease is free when it comes."""

TRIAL = timedelta(minutes=10)
"""porchlight-health gives a new slot five minutes to be steady before it
marks it bad and goes back. Past this, a doorbell still on the new version
has kept it."""

QUIET = timedelta(minutes=45)
"""An update that has said nothing for this long isn't going to. Generous:
a slow home connection downloading ~90 MB reports progress throughout, so
silence this long means the updater or the doorbell is gone."""

QUIET_HOUR = 3
"""Updates install between 3 and 4 in the morning at the doorbell. A
doorbell online in that hour is asked about a dozen times, harmlessly: an
update in flight is never offered again."""

RETRY_FAILED_AFTER = timedelta(hours=20)
"""A release whose download or install failed (not one that rolled back) is
tried again, but not the same night: a failure every five minutes is a
doorbell restarting nothing but its own attempts."""

RESTARTED = "The doorbell restarted and has not come back"
STOPPED_REPORTING = "The doorbell stopped reporting progress"


async def round_if_ours(r: Resources) -> None:
    """The round, if this copy holds the lease for it."""
    if await r.leases.claim(LEASE, lasting=LEASE_LASTS):
        await update_round(r, made_bundles(r), at=now())


async def update_round(r: Resources, store: Bundles | None, *, at: datetime) -> None:
    rollout = Rollout(r.db)

    # Trials that lasted the window.
    for trial in await rollout.in_state(("trial",), changed_before=at - TRIAL):
        if trial.doorbell_id is None or trial.update is None:
            continue
        kept = await rollout.set_state(
            trial.doorbell_id,
            "done",
            at=now(),
            only_if={"update.state": "trial", "update.version": trial.update.get("version")},
        )
        if kept is not None:
            await r.news.tell(trial.doorbell_id, software_frame(kept))
            log.info("Update: %s kept %s", trial.device_id, trial.update.get("version"))

    # Updates that went quiet.
    for quiet in await rollout.in_state(IN_FLIGHT, changed_before=at - QUIET):
        if quiet.doorbell_id is None or quiet.update is None:
            continue
        state = quiet.update.get("state")
        failed = await rollout.set_state(
            quiet.doorbell_id,
            "failed",
            at=now(),
            error=RESTARTED if state == "rebooting" else STOPPED_REPORTING,
            only_if={"update.state": state, "update.changedAt": quiet.update.get("changedAt")},
        )
        if failed is not None:
            await r.news.tell(quiet.doorbell_id, software_frame(failed))

    # Tonight's updates, for the doorbells online to take one.
    release = await Releases(r.db).latest()
    if release is None or store is None:
        return
    async for document in rollout.may_update_tonight():
        found = software_of(document)
        zone = document.get("timeZone")
        if found.doorbell_id is None or not due_tonight(
            found, zone if isinstance(zone, str) else None, release, at
        ):
            continue
        # Node's offerUpdate checks these again, as Update now does.
        if not found.online or not found.can("updater"):
            continue
        await offer(r, found.doorbell_id, found, release, store)


def due_tonight(found: Software, time_zone: str | None, release: Release, at: datetime) -> bool:
    """Whether a doorbell should be offered `release` now (Node's dueTonight)."""
    if not found.auto_update or found.version == release.version or found.failed_version == release.version:
        return False
    update = found.update or {}
    if update.get("state") in BUSY:
        return False
    if update.get("version") == release.version and update.get("state") == "failed":
        finished = update.get("finishedAt") or update.get("changedAt")
        if isinstance(finished, datetime) and at - finished < RETRY_FAILED_AFTER:
            return False
    return local_hour(time_zone, at) == QUIET_HOUR


def local_hour(time_zone: str | None, at: datetime) -> int:
    """The hour of the day at the doorbell, 0-23; in UTC for a doorbell with
    no time zone, or one Python doesn't know (Node's falls back the same)."""
    try:
        zone = ZoneInfo(time_zone or "UTC")
    except ZoneInfoNotFoundError, ValueError, OSError:
        # Not a zone's name ("", "../x", a folder of zones): as Intl's throw in Node.
        zone = ZoneInfo("UTC")
    return at.astimezone(zone).hour
