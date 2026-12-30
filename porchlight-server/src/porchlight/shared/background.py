"""Work that goes on after the answer has gone, and work done on a timer.

Node does both by not awaiting a promise (an alert's push, which mustn't hold
up the doorbell's acknowledgement) and with setInterval (the hourly
clean-up). Here each is a task the app keeps hold of: so it isn't collected
half done, so its failure is logged rather than lost, and so that at
shutdown the pushes get a few seconds to finish and the timers stop.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from typing import Any

log = logging.getLogger(__name__)


class Background:
    def __init__(self) -> None:
        self._work: set[asyncio.Task[None]] = set()
        self._timers: set[asyncio.Task[None]] = set()

    def start(self, work: Coroutine[Any, Any, None], *, what: str) -> asyncio.Task[None]:
        """Runs `work` without waiting for it. `what` names it in the log if
        it fails. Its task, for a caller that waits for it after all."""
        task = asyncio.get_running_loop().create_task(_logged(work, what))
        self._work.add(task)
        task.add_done_callback(self._work.discard)
        return task

    def every(
        self, period: timedelta, job: Callable[[], Awaitable[None]], *, what: str, first_after: timedelta
    ) -> None:
        """Runs `job` after `first_after`, then every `period`, until shutdown.
        A run that fails is logged, and the next one comes as usual."""

        async def repeat() -> None:
            await asyncio.sleep(first_after.total_seconds())
            while True:
                await _logged(job(), what)
                await asyncio.sleep(period.total_seconds())

        task = asyncio.get_running_loop().create_task(repeat())
        self._timers.add(task)
        task.add_done_callback(self._timers.discard)

    def keep(self, work: Callable[[], Coroutine[Any, Any, None]], *, what: str) -> None:
        """Runs `work` until shutdown (a listener), started again a second
        after it ends or fails, which is logged."""

        async def again() -> None:
            while True:
                await _logged(work(), what)
                await asyncio.sleep(1)

        task = asyncio.get_running_loop().create_task(again())
        self._timers.add(task)
        task.add_done_callback(self._timers.discard)

    async def idle(self) -> None:
        """Waits until the work started so far has finished (not the timers). For tests."""
        while self._work:
            await asyncio.wait(set(self._work))

    async def stop(self, *, grace: timedelta) -> None:
        """At shutdown: the timers stop now; the work gets `grace` to finish, then is cancelled."""
        for timer in self._timers:
            timer.cancel()
        unfinished = set(self._work)
        if unfinished:
            _, late = await asyncio.wait(unfinished, timeout=grace.total_seconds())
            for task in late:
                task.cancel()
            if late:
                log.warning("Shutting down with %d background task(s) unfinished", len(late))
        await asyncio.gather(*self._timers, *self._work, return_exceptions=True)


async def _logged(work: Awaitable[None], what: str) -> None:
    try:
        await work
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("%s failed", what)
