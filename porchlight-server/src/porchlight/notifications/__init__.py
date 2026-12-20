"""Notifications: browser push. The public key, each browser's
subscription and the test notification (Node's /api/push), moved first, on
2026-12-20. Sending a doorbell's alerts moves with Events, from Node's
inbox reader, and then runs in the worker.

Other modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from porchlight.notifications._routes import router, web_push
from porchlight.shared.resources import Resources


async def start(r: Resources) -> None:
    """Run once when the api starts. Builds the push sender now rather than
    on the first request, so a key pair that doesn't match stops the server
    at once (and a deploy rolls back) instead of failing on the first test."""
    r.per_app(web_push)


__all__ = ["router", "start"]
