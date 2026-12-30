"""Screens: the browsers' live line to the server (/signal), moved from Node
in module 9 (2026-12-29). Above the modules, beside removals and devicelink,
because a screen reaches into several: Accounts (who is calling), Doorbells
(whether they belong, presence, the Wi-Fi reading), Live view (who is
watching, talking and recording, and the viewers' `watching` and `leave`).

Every copy of the api holds its own screens (_registry.py) and hears all
the news and orders through Redis (_listener.py), passing on what concerns
the screens it holds. What a screen does is _socket.py.

Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

from porchlight.screens import _socket
from porchlight.screens._listener import listen
from porchlight.screens._registry import MARK_EVERY, screens_of
from porchlight.shared.resources import Resources

router = APIRouter()
router.include_router(_socket.router)


async def start(r: Resources) -> None:
    """Run once when the api starts: this copy's screens hear the news and
    orders, and are marked as here every half minute."""
    screens = screens_of(r)
    r.hub.listen(news=screens.news, orders=screens.order)
    redis = r.redis
    if redis is not None:
        r.background.keep(lambda: listen(redis, r.hub), what="Listening on Redis")
    r.background.every(
        MARK_EVERY, screens.refresh, what="Marking this copy's screens", first_after=MARK_EVERY
    )


__all__ = ["router", "start"]
