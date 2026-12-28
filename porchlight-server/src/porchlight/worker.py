"""The worker part, since module 8 (2026-12-28): the doorbells' inbox (the
alerts and replies they send through IoT Core: devicelink) and the
five-minute update round (updates). The composition root for these, as
api.py is for the routes.

ECS stops a task with SIGTERM. The worker then takes no more messages:
the long poll in hand runs out (twenty seconds at most), what it brought is
handled and deleted, and the process exits. The task's stop timeout leaves
room for that (server.tf). Two jobs that once looked like the worker's are
the api's: an alert sent over HTTPS has its pushes go out after its answer
(shared/background.py), and the hourly clean-up runs in every copy of the
api, done by whichever holds the hour's lease (events/_retention.py).
"""

import asyncio
import logging
import signal
import threading
from types import FrameType

from porchlight import devicelink, updates
from porchlight.devicelink import Queue
from porchlight.shared.doorbell_link import DoorbellLink
from porchlight.shared.redis import News, Orders
from porchlight.shared.resources import open_resources
from porchlight.shared.settings import Settings, get_settings

log = logging.getLogger(__name__)


def run(settings: Settings | None = None, stop: threading.Event | None = None) -> None:
    """Runs until SIGTERM or SIGINT, or until `stop` is set."""
    stopping = stop or threading.Event()

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stopping.set()

    previous = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
    for signum in previous:
        signal.signal(signum, request_stop)
    try:
        asyncio.run(work(settings or get_settings(), stopping))
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


async def work(
    settings: Settings,
    stop: threading.Event,
    *,
    queue: Queue | None = None,
    news: News | None = None,
    orders: Orders | None = None,
    link: DoorbellLink | None = None,
) -> None:
    """The worker's jobs, until `stop` is set. `queue`, `news`, `orders` and
    `link` stand in for SQS, Redis and IoT Core, for tests. Raises if the
    inbox stops reading on its own, so the process exits and ECS starts
    another."""
    stopping = asyncio.Event()
    async with open_resources(settings, news=news, orders=orders, link=link) as r:
        updates.start_round(r)
        reader = devicelink.inbox(r, queue)
        reading = asyncio.create_task(reader.read(stopping)) if reader is not None else None
        told = asyncio.create_task(asyncio.to_thread(stop.wait))
        log.info(
            "Worker started: %s", "the inbox and the update round" if reader else "the update round only"
        )
        try:
            waiting = {told} if reading is None else {told, reading}
            await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            stopping.set()
            if reading is not None:
                if not told.done():
                    reading.result()  # its failure, if that is why it ended
                    raise RuntimeError("The device inbox stopped reading")
                await reading
        finally:
            # The thread waiting on `stop` returns, so the process can exit.
            stop.set()
            await told
    log.info("Worker stopped")
