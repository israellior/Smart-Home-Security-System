"""Updates: new software for the doorbells.

The catalogue moved on 2026-12-21: the build machine registering and
publishing releases, and the app reading the latest (Node's /api/releases).
Publishing an older version again rolls the fleet back here (quirk 10).

Update now moved in module 5 (2026-12-28): the owner asking a doorbell to
install the latest release now (_update_now.py), claimed in the write as
Node claims it (_rollout.py). The rest of the rollout came in module 8:
following the doorbell's reports and its hello (_reports.py, which the
devicelink package's inbox reader hands here), and the five-minute round
in the worker (_round.py: trials, quiet updates, the 3 a.m. offers).

Other modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

from porchlight.shared.resources import Resources
from porchlight.updates import _round, _routes, _update_now
from porchlight.updates._releases import Releases
from porchlight.updates._reports import hello, reported
from porchlight.updates._routes import made_bundles

router = APIRouter()
router.include_router(_routes.router)
router.include_router(_update_now.router)


async def start(r: Resources) -> None:
    """Run once when the api starts: the releases' indexes, as Node makes
    them, and the bucket's client, so no request waits for it to be made."""
    await Releases(r.db).prepare()
    made_bundles(r)


def start_round(r: Resources) -> None:
    """Run once when the worker starts: the update round's timer."""
    r.background.every(
        _round.EVERY, lambda: _round.round_if_ours(r), what="Update round", first_after=_round.FIRST_AFTER
    )


__all__ = ["hello", "reported", "router", "start", "start_round"]
