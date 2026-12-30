"""Who is watching each doorbell through KVS, and what its call should do
about it: Node's services/media/viewerSessions.js, rule for rule.

In KVS Multi-viewer the doorbell's only peer is AWS's storage session, which
tells it nothing about viewers, so it can't see the last one leave and end
the call itself. This keeps the list instead, and decides three things from
it:

- when to join a viewer to the storage session: once its socket to the
  channel is open (its first `watching`) and the doorbell has said it is
  live, because a viewer joined before either is connected and dropped;
- when to keep the doorbell's call going: `viewer-requested` again a minute
  after the last one while anyone is watching (the doorbell stops a call two
  and a half minutes after the last it was sent);
- when to end it: `call-end`, a short while after the last viewer goes.

A session is one viewer's connection, not a person: the same person on a
phone and a laptop is two, because AWS counts connections, and allows three.

**A pure state machine.** Each change takes the call as it stands (or None)
and the time, and leaves the call as it is after, with what to do about it:
Commands (GoF) for the shell to carry out once the call is saved (asking the
doorbell, ending its call, joining a viewer, telling the screens, letting go
of a talk turn). Nothing here waits on anything, so the tests drive it with a
clock instead of timers. The shell (_calls.py) runs each change under the
doorbell's lock and keeps the call in Redis, so every copy sees one call.

Node's timers are times in the call: each session's expiry, the next keep-
alive, the linger before `call-end`. `due` does whatever has come, and the
sweep runs it when the soonest of them (`next_due`) arrives. One difference:
Node's keep-alive ran every minute from the call's start; here it is a minute
after the last ask, which meets the doorbell's deadline the same.
"""

import json
from dataclasses import asdict, dataclass, field
from typing import Any

MAX_VIEWERS = 3

FIRST_WORD = 30.0
"""A new session has this long to say its first `watching`: the browser is
opening its socket to the channel, which takes a second or two."""
SILENCE = 75.0
"""Then this long between renewals. The browser renews every thirty seconds
once it has a picture, so two may go missing."""
SOCKET_GRACE = 15.0
"""A session whose socket to us closed: long enough for that socket to come
back (a blip on our side must not cost a working picture), short enough that
a closed tab stops being "watching" soon."""
KEEPALIVE = 60.0
"""`viewer-requested` again, while anyone is watching. Two can be lost
within the doorbell's two and a half minutes."""
LINGER = 10.0
"""After the last viewer leaves, before `call-end`: a reload comes straight
back into the running call instead of waiting for a new one."""
REJOIN_GAP = 6.0
"""Between two joins of one viewer. Joining takes about two seconds to show
a picture, so asking again sooner only gets in its way."""
RESTART_GAP = 15.0
"""Between asking a doorbell whose call ended to start another. It may have
ended because it can't run at all, and asking every second for that is a
process started and killed every second."""
JOIN_LASTS = 15.0
"""A join still in hand after this went with the copy making it (new here:
Node's was in its own memory, and went with it)."""

TOO_MANY = "Three people are already watching this doorbell. Try again when one of them leaves."


class TooManyViewers(Exception):
    def __init__(self) -> None:
        super().__init__(TOO_MANY)


@dataclass
class Session:
    client_id: str
    user_id: str
    name: str
    socket: str | None = None
    """The socket (to us) it last renewed over, by its id; None once that closed."""
    ready: bool = False
    """Its first `watching` came: its socket to the channel is open."""
    connected: bool = False
    """It has a picture, as it last said."""
    wants_join: bool = True
    joining_since: float | None = None
    last_join_at: float = 0.0
    expires_at: float = 0.0
    why: str = "never-connected"
    """What its expiry means, for the log and the talk turn: never-connected, silent, socket-closed."""


@dataclass
class Call:
    doorbell: str
    device_id: str
    """Its name on the hardware, for what is said to it."""
    channel_arn: str
    sessions: dict[str, Session] = field(default_factory=dict[str, Session])
    """By client ID, in the order they came."""
    live: bool = False
    heard: bool = False
    """Whether the doorbell has reported a live call since the call was last
    new or ended (Node's NO_SESSION when not): whatever it reports live next
    is a new storage session."""
    storage_session: str | None = None
    last_request_at: float = 0.0
    linger_until: float | None = None


@dataclass(frozen=True)
class Adoption:
    """What taking back a session the call doesn't know needs: it was opened
    on a copy that has since gone, or before the call was forgotten."""

    device_id: str
    channel_arn: str
    name: str | None


# The Commands.


@dataclass(frozen=True)
class AskForCall:
    """`viewer-requested` to the doorbell: start or keep up the call."""

    device_id: str


@dataclass(frozen=True)
class EndCall:
    """`call-end` to the doorbell."""

    device_id: str


@dataclass(frozen=True)
class JoinViewer:
    """JoinStorageSessionAsViewer for one viewer; `since` marks the attempt."""

    channel_arn: str
    client_id: str
    since: float


@dataclass(frozen=True)
class TellViewers:
    """Who is watching, once each, with their names, to the screens."""

    viewers: list[dict[str, str]]


@dataclass(frozen=True)
class TellLive:
    """Whether the doorbell's call is up, to the screens."""

    live: bool


@dataclass(frozen=True)
class SessionEnded:
    """A viewer who has gone has stopped talking: their own session's turn goes."""

    user_id: str
    client_id: str
    why: str


type Effect = AskForCall | EndCall | JoinViewer | TellViewers | TellLive | SessionEnded


def viewers_of(call: Call | None) -> list[dict[str, str]]:
    """Who is watching, once each: the first session's place, the last one's name."""
    if call is None:
        return []
    people: dict[str, dict[str, str]] = {}
    for s in call.sessions.values():
        people[s.user_id] = {"userId": s.user_id, "name": s.name}
    return list(people.values())


def session_of(call: Call | None, client_id: str, user_id: str) -> Session | None:
    s = call.sessions.get(client_id) if call is not None else None
    return s if s is not None and s.user_id == user_id else None


def next_due(call: Call | None) -> float | None:
    """When `due` next has something to do, or never."""
    if call is None:
        return None
    times = [s.expires_at for s in call.sessions.values()]
    if call.sessions:
        times.append(call.last_request_at + KEEPALIVE)
    elif call.linger_until is not None:
        times.append(call.linger_until)
    return min(times) if times else None


class Change:
    """One change to one doorbell's call, at one moment. `call` is what it
    is after (None: there is no call); `effects`, what to do about it."""

    def __init__(self, call: Call | None, now: float) -> None:
        self.call = call
        self.now = now
        self.effects: list[Effect] = []

    # What the routes and the socket ask.

    def open(self, doorbell: str, adoption: Adoption, *, client_id: str, user_id: str, name: str) -> None:
        """A new viewer: asks the doorbell for its call. Raises TooManyViewers
        at three. `client_id` is the server's, already signed into its URL."""
        if self.count >= MAX_VIEWERS:
            raise TooManyViewers
        call = self._call_for(doorbell, adoption)
        s = self._add(call, client_id=client_id, user_id=user_id, name=name)
        self._expire_in(s, FIRST_WORD, "never-connected")
        self._ask(call)
        self.effects.append(TellViewers(viewers_of(call)))

    def reissue(self, client_id: str, user_id: str) -> bool:
        """The same viewer asking for a fresh URL (AWS closed its socket to
        the channel). Whether the session is still theirs."""
        s = session_of(self.call, client_id, user_id)
        if s is None:
            return False
        if s.ready:
            self._expire_in(s, SILENCE, "silent")
        else:
            self._expire_in(s, FIRST_WORD, "never-connected")
        return True

    def renew(
        self,
        doorbell: str,
        client_id: str,
        user_id: str,
        socket: str,
        *,
        connected: bool,
        adoption: Adoption | None = None,
    ) -> bool:
        """`watching`, from the viewer's browser: its socket to the channel is
        open, and whether it has a picture. Its first makes it joinable; one
        without a picture a while after the last join is joined again (the
        safety net for a join that went nowhere, and for a viewer the storage
        session dropped).

        A session the call doesn't know is opened again under the same client
        ID with `adoption`, if there is room: the browser's picture never
        depended on us. False if it isn't (or is no longer) a session, and
        the browser should stop."""
        s = session_of(self.call, client_id, user_id)
        call = self.call
        if s is None:
            if call is not None and client_id in call.sessions:
                return False  # somebody else's
            if adoption is None or self.count >= MAX_VIEWERS:
                return False
            call = self._call_for(doorbell, adoption)
            s = self._add(call, client_id=client_id, user_id=user_id, name=adoption.name or "Someone")
            self._ask(call)
            self.effects.append(TellViewers(viewers_of(call)))
        if call is None:  # it has one by now; for the type checker
            return False
        s.socket = socket
        s.ready = True
        s.connected = connected
        if s.connected:
            s.wants_join = False
        elif not self._joining(s) and self.now - s.last_join_at >= REJOIN_GAP:
            s.wants_join = True
        self._expire_in(s, SILENCE, "silent")
        self._maybe_join(call, s)
        return True

    def leave(self, client_id: str, user_id: str) -> None:
        """The viewer left, and said so."""
        s = session_of(self.call, client_id, user_id)
        if self.call is not None and s is not None:
            self._end(self.call, s, "left")

    def socket_closed(self, socket: str) -> None:
        """A browser's socket to us closed: its sessions get a short grace."""
        if self.call is None:
            return
        for s in self.call.sessions.values():
            if s.socket == socket:
                s.socket = None
                self._expire_in(s, SOCKET_GRACE, "socket-closed")

    def end_sessions_of(self, user_id: str) -> None:
        """Someone removed from the doorbell: their sessions end now."""
        if self.call is None:
            return
        for s in list(self.call.sessions.values()):
            if s.user_id == user_id:
                self._end(self.call, s, "removed")

    def forget(self) -> None:
        """The doorbell was deleted: nothing to end and nobody to tell it to."""
        call = self.call
        if call is None:
            return
        self.call = None
        for s in call.sessions.values():
            self.effects.append(SessionEnded(user_id=s.user_id, client_id=s.client_id, why="deleted"))
        self.effects.append(TellViewers([]))

    def join_done(self, client_id: str, since: float) -> None:
        """A join this copy made has come back, either way."""
        s = self.call.sessions.get(client_id) if self.call is not None else None
        if s is not None and s.joining_since == since:
            s.joining_since = None

    # What the doorbell says.

    def doorbell_status(self, state: str, session: str | None) -> None:
        """`call-status` from the doorbell: `live` with the id of its storage
        session, `down` while it rejoins, `ended` when the call process exits.

        A doorbell nobody is watching is left alone, even when live: after a
        restart its viewers are on their way back, and its own deadline ends
        a call nobody renews."""
        call = self.call
        if call is None:
            return
        if state == "live":
            # A new storage session drops every viewer of the last one (they
            # were peers of a session that is gone), so all of them join
            # again. Not on the first one heard of, though: after a restart a
            # viewer with a picture is already on it.
            if not call.heard or session != call.storage_session:
                known = call.heard
                call.heard, call.storage_session = True, session
                for s in call.sessions.values():
                    if known or not s.connected:
                        s.wants_join = True
                        s.last_join_at = 0.0
            self._set_live(call, True)
            for s in call.sessions.values():
                self._maybe_join(call, s)
            return

        self._set_live(call, False)
        if state == "ended":
            call.heard, call.storage_session = False, None
            for s in call.sessions.values():
                s.connected = False
                s.wants_join = True
                s.last_join_at = 0.0
            if call.sessions and self.now - call.last_request_at >= RESTART_GAP:
                self._ask(call)

    # The timers.

    def due(self) -> None:
        """Whatever has come by now: expired sessions end, an empty call that
        has lingered long enough is ended, and a watched one is asked again."""
        call = self.call
        if call is None:
            return
        for s in list(call.sessions.values()):
            if s.expires_at <= self.now:
                self._end(call, s, s.why)
        if not call.sessions:
            if call.linger_until is None or call.linger_until <= self.now:
                self.call = None
                self.effects.append(EndCall(call.device_id))
        elif self.now >= call.last_request_at + KEEPALIVE:
            self._ask(call)

    # Underneath.

    @property
    def count(self) -> int:
        return len(self.call.sessions) if self.call is not None else 0

    def _call_for(self, doorbell: str, adoption: Adoption) -> Call:
        call = self.call
        if call is None:
            call = self.call = Call(
                doorbell=doorbell, device_id=adoption.device_id, channel_arn=adoption.channel_arn
            )
        # The freshest the caller has.
        call.device_id, call.channel_arn = adoption.device_id, adoption.channel_arn
        call.linger_until = None
        return call

    def _add(self, call: Call, *, client_id: str, user_id: str, name: str) -> Session:
        s = Session(client_id=client_id, user_id=user_id, name=name)
        call.sessions[client_id] = s
        return s

    def _ask(self, call: Call) -> None:
        call.last_request_at = self.now
        self.effects.append(AskForCall(call.device_id))

    def _expire_in(self, s: Session, seconds: float, why: str) -> None:
        s.expires_at, s.why = self.now + seconds, why

    def _joining(self, s: Session) -> bool:
        return s.joining_since is not None and self.now - s.joining_since < JOIN_LASTS

    def _maybe_join(self, call: Call, s: Session) -> None:
        if not call.live or not s.ready or not s.wants_join or self._joining(s):
            return
        s.joining_since = self.now
        s.wants_join = False
        s.last_join_at = self.now
        self.effects.append(JoinViewer(call.channel_arn, s.client_id, self.now))

    def _set_live(self, call: Call, live: bool) -> None:
        if call.live == live:
            return
        call.live = live
        self.effects.append(TellLive(live))

    def _end(self, call: Call, s: Session, why: str) -> None:
        if call.sessions.get(s.client_id) is not s:
            return
        del call.sessions[s.client_id]
        self.effects.append(SessionEnded(user_id=s.user_id, client_id=s.client_id, why=why))
        self.effects.append(TellViewers(viewers_of(call)))
        if call.sessions:
            return
        call.linger_until = self.now + LINGER


def dumps(call: Call) -> str:
    return json.dumps(asdict(call), separators=(",", ":"))


def loads(text: str | None) -> Call | None:
    """A call as saved; None for none, or for one that can't be read (logged
    by the caller as nothing: a call is rebuilt by its viewers' renewals)."""
    if text is None:
        return None
    try:
        saved: dict[str, Any] = json.loads(text)
        sessions = {key: Session(**value) for key, value in saved.pop("sessions").items()}
        return Call(**saved, sessions=sessions)
    except ValueError, TypeError, KeyError, AttributeError:
        return None
