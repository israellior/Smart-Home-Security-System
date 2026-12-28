"""The `porchlight` command, which picks the part a copy runs."""

import signal
import threading

import pytest

from porchlight import worker
from porchlight.__main__ import main
from tests.helpers import settings


def test_the_command_runs_only_the_parts_it_knows() -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["something-else"])

    assert stopped.value.code == 2


def test_the_worker_exits_when_told_to_stop_and_gives_the_signals_back() -> None:
    before = signal.getsignal(signal.SIGINT)
    stop = threading.Event()
    stop.set()

    worker.run(settings("mongodb://127.0.0.1:1/never-asked"), stop)

    assert signal.getsignal(signal.SIGINT) is before
