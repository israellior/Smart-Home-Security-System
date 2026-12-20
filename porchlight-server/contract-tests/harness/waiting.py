"""Waiting for something the server does after it has answered.

What a doorbell says goes through a queue, so the server acts on it a moment
later, and the only way to see that is to look again.
"""

import time
from collections.abc import Callable


def eventually[T](look: Callable[[], T], until: Callable[[T], bool], within: float = 10.0) -> T:
    """Looks again until what it sees passes `until`; what it saw last."""
    deadline = time.monotonic() + within
    while True:
        seen = look()
        if until(seen):
            return seen
        if time.monotonic() > deadline:
            raise AssertionError(f"still {seen!r} after {within} s")
        time.sleep(0.2)
