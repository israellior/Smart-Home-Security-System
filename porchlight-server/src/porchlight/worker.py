"""The worker part: in time the doorbells' inbox (the alerts and replies
they send through IoT Core) and the five-minute update tick.

There are no jobs yet. Each one arrives in step 4, with the module that owns
it. Until then the worker starts, waits to be stopped (ECS stops a task with
SIGTERM), and exits cleanly. Two jobs that once looked like the worker's are
the api's: an alert's pushes go out after its answer (shared/background.py),
and the hourly clean-up runs in every copy of the api, done by whichever
holds the hour's lease in Redis (events/_retention.py).
"""

import logging
import signal
import threading
from types import FrameType

log = logging.getLogger(__name__)


def run(stop: threading.Event | None = None) -> None:
    """Runs until SIGTERM or SIGINT, or until `stop` is set."""
    stopping = stop or threading.Event()

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stopping.set()

    previous = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
    for signum in previous:
        signal.signal(signum, request_stop)
    try:
        log.info("Worker started, with no jobs yet")
        stopping.wait()
        log.info("Worker stopped")
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
