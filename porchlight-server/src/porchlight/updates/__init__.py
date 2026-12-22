"""Updates: new software for the doorbells.

The catalogue moved on 2026-12-21: the build machine registering and
publishing releases, and the app reading the latest (Node's /api/releases).
Publishing an older version again rolls the fleet back here (quirk 10).

The rollout stays in Node for now: asking a doorbell to update (Update now),
following its reports and its hello, and the five-minute tick (trials, quiet
updates, the 3 a.m. offers). It tells the browsers about every step through
Node's /signal sockets, and the reports come through Node's inbox reader, so
it moves whole with those (docs/backend-rewrite-plan.md, "Module 2").

Other modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from porchlight.shared.resources import Resources
from porchlight.updates._releases import Releases
from porchlight.updates._routes import made_bundles, router


async def start(r: Resources) -> None:
    """Run once when the api starts: the releases' indexes, as Node makes
    them, and the bucket's client, so no request waits for it to be made."""
    await Releases(r.db).prepare()
    made_bundles(r)


__all__ = ["router", "start"]
