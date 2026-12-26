"""Work after the answer, and work on a timer (shared/background.py)."""

import asyncio
from datetime import timedelta

import pytest

from porchlight.shared.background import Background

SOON = timedelta(milliseconds=10)


def test_work_runs_without_being_waited_for_and_its_failure_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    done: list[str] = []

    async def scenario() -> None:
        background = Background()

        async def push() -> None:
            await asyncio.sleep(0.01)
            done.append("pushed")

        async def broken() -> None:
            raise RuntimeError("the push service is down")

        background.start(push(), what="Alert")
        background.start(broken(), what="Other alert")
        assert done == []
        await background.idle()

    asyncio.run(scenario())

    assert done == ["pushed"]
    assert "Other alert failed" in caplog.text


def test_a_timer_runs_again_after_a_run_that_failed(caplog: pytest.LogCaptureFixture) -> None:
    runs: list[int] = []

    async def scenario() -> None:
        background = Background()
        third_run = asyncio.Event()

        async def job() -> None:
            runs.append(len(runs))
            if len(runs) == 3:
                third_run.set()
            if len(runs) == 1:
                raise RuntimeError("the database blinked")

        background.every(SOON, job, what="Sweep", first_after=SOON)
        await third_run.wait()
        await background.stop(grace=SOON)

    asyncio.run(asyncio.wait_for(scenario(), 5))

    assert len(runs) >= 3
    assert "Sweep failed" in caplog.text


def test_shutdown_stops_the_timers_and_gives_work_its_grace_then_cancels_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    finished: list[str] = []

    async def scenario() -> None:
        background = Background()

        async def quick() -> None:
            await asyncio.sleep(0.01)
            finished.append("quick")

        async def stuck() -> None:
            await asyncio.sleep(60)
            finished.append("stuck")

        async def never() -> None:
            finished.append("timer")

        background.every(timedelta(hours=1), never, what="Sweep", first_after=timedelta(hours=1))
        background.start(quick(), what="Quick")
        background.start(stuck(), what="Stuck")
        await background.stop(grace=timedelta(milliseconds=100))

    asyncio.run(asyncio.wait_for(scenario(), 5))

    assert finished == ["quick"]
    assert "1 background task(s) unfinished" in caplog.text
