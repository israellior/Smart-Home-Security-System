"""The app's live line to the server: the /signal socket, as a browser uses it.

The browser opens it, says `hello` with its sign-in and the doorbell it has
open, and from then on is told what happens there. The app ignores frame
types it doesn't know, and so do these helpers: `next` skips to the type it
is asked for.
"""

import json
import time
from contextlib import ExitStack
from typing import Any

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from harness import bench
from harness.people import Person

URL = bench.BASE_URL.replace("http", "ws", 1).rstrip("/") + "/signal"

UNAUTHORIZED = 4002
"""Refused or cut off for good: the app does not reconnect on this code."""
NO_HELLO = 4003
TOO_BIG = 1009


class Socket:
    """One browser's socket."""

    def __init__(self, ws: ClientConnection) -> None:
        self._ws = ws

    def send(self, frame: dict[str, Any]) -> None:
        self._ws.send(json.dumps(frame))

    def send_text(self, text: str) -> None:
        self._ws.send(text)

    def next(self, kind: str, within: float = 5.0) -> dict[str, Any]:
        """The next frame of this type, skipping any others."""
        deadline = time.monotonic() + within
        while True:
            try:
                frame = self._receive(deadline)
            except ConnectionClosed as closed:
                raise AssertionError(f"closed ({_code(closed)}) before a {kind!r} frame") from None
            if frame is None:
                raise AssertionError(f"no {kind!r} frame within {within} s")
            if frame.get("type") == kind:
                return frame

    def frames(self, within: float = 1.0) -> list[dict[str, Any]]:
        """Every frame that arrives in this time, for checking what did not."""
        deadline = time.monotonic() + within
        seen = []
        try:
            while (frame := self._receive(deadline)) is not None:
                seen.append(frame)
        except ConnectionClosed:
            pass
        return seen

    def closed(self, within: float = 5.0) -> int:
        """Waits for the server to close the socket. Its close code."""
        deadline = time.monotonic() + within
        try:
            while self._receive(deadline) is not None:
                pass
        except ConnectionClosed as closed:
            return _code(closed)
        raise AssertionError(f"still open after {within} s")

    def close(self) -> None:
        """The browser closes it: a tab closed, a page left."""
        self._ws.close()

    def _receive(self, deadline: float) -> dict[str, Any] | None:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        try:
            return json.loads(self._ws.recv(timeout=left))
        except TimeoutError:
            return None


def _code(closed: ConnectionClosed) -> int | None:
    return closed.rcvd.code if closed.rcvd else None


class Sockets:
    """Every socket a test opens, closed when the test ends."""

    def __init__(self) -> None:
        self._stack = ExitStack()

    def open(self) -> Socket:
        """A socket that has said nothing yet."""
        return Socket(self._stack.enter_context(connect(URL, open_timeout=10)))

    def hello(self, token: str | None, doorbell_id: str | None, role: str | None = "browser") -> Socket:
        """Opens a socket and says hello. A None leaves that field out."""
        socket = self.open()
        frame = {"type": "hello", "role": role, "deviceId": doorbell_id, "token": token}
        socket.send({name: value for name, value in frame.items() if value is not None})
        return socket

    def browser(self, person: Person, doorbell_id: str) -> tuple[Socket, dict[str, Any]]:
        """A member's app with this doorbell open: the socket and its `hello-ok`."""
        socket = self.hello(person.access_token, doorbell_id)
        return socket, socket.next("hello-ok")

    def close_all(self) -> None:
        self._stack.close()
