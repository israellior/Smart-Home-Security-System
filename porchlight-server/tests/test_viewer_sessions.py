"""Who is watching each doorbell, and what its call does about it
(liveview/_sessions.py): Node's test/viewerSessions.test.js, case for case,
and then what is new here.

The machine is pure, so these drive it as the shell does, with a clock
instead of timers: every change starts from the call as saved (through JSON,
as Redis keeps it), and `tick` runs `due` whenever the soonest of its times
comes, in order, as Node's timers fired. A join comes back at once.
"""

import itertools
from collections.abc import Callable
from typing import Any

import pytest

from porchlight.liveview._sessions import (
    FIRST_WORD,
    JOIN_LASTS,
    KEEPALIVE,
    LINGER,
    MAX_VIEWERS,
    REJOIN_GAP,
    RESTART_GAP,
    SILENCE,
    SOCKET_GRACE,
    Adoption,
    AskForCall,
    Call,
    Change,
    EndCall,
    JoinViewer,
    SessionEnded,
    TellLive,
    TellViewers,
    TooManyViewers,
    dumps,
    loads,
    next_due,
    session_of,
    viewers_of,
)

DOORBELL = "d1"
DEVICE = "porch-2"
CHANNEL = "arn:aws:kinesisvideo:eu-west-1:000000000000:channel/porchlight-porch-2/1"
TAKING_BACK = Adoption(device_id=DEVICE, channel_arn=CHANNEL, name="Ana")
START = 1000.0


class Doorbell:
    """One doorbell's call, kept as the shell keeps it, and what reached the
    outside, in Node's test's words: ('request', device), ('end', device),
    ('join', client, channel), ('viewers', names), ('live', live),
    ('ended', client, why)."""

    def __init__(self, *, join: Callable[[str], None] | None = None) -> None:
        self.call: Call | None = None
        self.now = START
        self.calls: list[tuple[Any, ...]] = []
        self._join = join
        self._sockets = itertools.count(1)

    def change[T](self, how: Callable[[Change], T]) -> T:
        saved = loads(dumps(self.call)) if self.call is not None else None
        c = Change(saved, self.now)
        result = how(c)
        self.call = c.call
        for effect in c.effects:
            self._carry_out(effect)
        return result

    def _carry_out(self, effect: object) -> None:
        match effect:
            case AskForCall(device_id=device):
                self.calls.append(("request", device))
            case EndCall(device_id=device):
                self.calls.append(("end", device))
            case TellViewers(viewers=viewers):
                self.calls.append(("viewers", [v["name"] for v in viewers]))
            case TellLive(live=live):
                self.calls.append(("live", live))
            case SessionEnded(client_id=client, why=why):
                self.calls.append(("ended", client, why))
            case JoinViewer(channel_arn=channel, client_id=client, since=since):
                self.calls.append(("join", client, channel))
                try:
                    if self._join is not None:
                        self._join(client)
                finally:
                    self.change(lambda c: c.join_done(client, since))
            case _:
                raise AssertionError(effect)

    # What Node's test called on its sessions.

    def open(self, client_id: str, user_id: str = "u1", name: str = "Ana") -> None:
        self.change(
            lambda c: c.open(
                DOORBELL,
                Adoption(device_id=DEVICE, channel_arn=CHANNEL, name=None),
                client_id=client_id,
                user_id=user_id,
                name=name,
            )
        )

    def renew(
        self,
        client_id: str,
        user_id: str = "u1",
        socket: str | None = None,
        *,
        connected: bool,
        adoption: Adoption | None = None,
    ) -> bool:
        over = socket or f"socket-{next(self._sockets)}"  # Node's `{}`: a new one each time
        return self.change(
            lambda c: c.renew(DOORBELL, client_id, user_id, over, connected=connected, adoption=adoption)
        )

    def status(self, state: str, session: str | None = None) -> None:
        self.change(lambda c: c.doorbell_status(state, session))

    def leave(self, client_id: str, user_id: str = "u1") -> None:
        self.change(lambda c: c.leave(client_id, user_id))

    def tick(self, seconds: float) -> None:
        until = self.now + seconds
        for _ in range(10_000):
            due = next_due(self.call)
            if due is None or due > until:
                break
            self.now = max(self.now, due)
            self.change(lambda c: c.due())
        else:
            raise AssertionError("due never moved on")
        self.now = until

    def count(self, kind: str | None = None) -> int:
        if kind is None:
            return len(self.call.sessions) if self.call is not None else 0
        return sum(1 for c in self.calls if c[0] == kind)

    def joined(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "join"]

    def ended(self) -> list[tuple[Any, ...]]:
        return [c for c in self.calls if c[0] == "ended"]

    def belongs_to(self, client_id: str, user_id: str) -> bool:
        return session_of(self.call, client_id, user_id) is not None


@pytest.fixture
def s() -> Doorbell:
    return Doorbell()


def test_opening_asks_the_doorbell_for_its_call_at_once_then_every_minute(s: Doorbell) -> None:
    s.open("viewer-a")
    assert s.count("request") == 1
    # Renewing every thirty seconds, as a browser with a picture does.
    for _ in range(4):
        s.renew("viewer-a", connected=True)
        s.tick(KEEPALIVE / 2)
    assert s.count("request") == 3
    # A viewer that stops renewing is gone, and so is the asking: the last
    # renewal, at 90 s, runs out at 165 s, before the ask due at 180 s.
    s.tick(SILENCE + KEEPALIVE)
    assert s.count("request") == 3


def test_a_viewer_is_joined_only_once_its_socket_is_open_and_the_doorbell_is_live_socket_first(
    s: Doorbell,
) -> None:
    s.open("viewer-a")
    s.renew("viewer-a", connected=False)
    assert s.joined() == []
    s.status("live", "kvs-1")
    assert s.joined() == ["viewer-a"]
    assert next(c for c in s.calls if c[0] == "join")[2] == CHANNEL


def test_a_viewer_is_joined_only_once_its_socket_is_open_and_the_doorbell_is_live_doorbell_first(
    s: Doorbell,
) -> None:
    s.open("viewer-a")
    s.status("live", "kvs-1")
    assert s.joined() == [], "its socket to the channel is not open yet"
    s.renew("viewer-a", connected=False)
    assert s.joined() == ["viewer-a"]


def test_a_fourth_viewer_is_refused_and_the_same_person_twice_counts_twice(s: Doorbell) -> None:
    s.open("viewer-a", "u1", "Ana")
    s.open("viewer-b", "u1", "Ana")
    s.open("viewer-c", "u2", "Ben")
    with pytest.raises(TooManyViewers):
        s.open("viewer-d", "u3", "Cy")
    assert s.count() == MAX_VIEWERS
    # Who is watching is people, once each.
    assert sorted(v["name"] for v in viewers_of(s.call)) == ["Ana", "Ben"]


def test_the_last_viewer_leaving_ends_the_call_after_the_linger_not_before(s: Doorbell) -> None:
    s.open("viewer-a")
    s.leave("viewer-a")
    s.tick(LINGER - 0.5)
    assert s.count("end") == 0
    s.tick(0.5)
    assert s.count("end") == 1
    # And nothing keeps asking for a call nobody is watching.
    asked = s.count("request")
    s.tick(KEEPALIVE * 3)
    assert s.count("request") == asked
    assert s.call is None


def test_a_reload_inside_the_linger_keeps_the_call_running(s: Doorbell) -> None:
    s.open("viewer-a")
    s.status("live", "kvs-1")
    s.leave("viewer-a")
    s.tick(LINGER / 2)
    s.open("viewer-b")
    s.tick(LINGER)
    assert s.count("end") == 0
    # Still live: the new viewer is joined as soon as its socket is open.
    s.renew("viewer-b", connected=False)
    assert s.joined() == ["viewer-b"]


def test_a_viewer_without_a_picture_is_joined_again_after_the_gap_and_not_sooner(s: Doorbell) -> None:
    s.open("viewer-a")
    s.status("live", "kvs-1")
    s.renew("viewer-a", connected=False)
    s.tick(REJOIN_GAP - 1)
    s.renew("viewer-a", connected=False)
    assert s.joined() == ["viewer-a"]
    s.tick(1)
    s.renew("viewer-a", connected=False)
    assert s.joined() == ["viewer-a", "viewer-a"]
    # With a picture, never.
    s.tick(REJOIN_GAP * 2)
    s.renew("viewer-a", connected=True)
    assert len(s.joined()) == 2


def test_a_new_storage_session_on_the_doorbell_joins_every_viewer_again(s: Doorbell) -> None:
    s.open("viewer-a", "u1")
    s.open("viewer-b", "u2")
    s.status("live", "kvs-1")
    s.renew("viewer-a", "u1", connected=False)
    s.renew("viewer-b", "u2", connected=False)
    s.renew("viewer-a", "u1", connected=True)
    s.renew("viewer-b", "u2", connected=True)
    # The doorbell rejoined (its hour, or its network): both pictures were on
    # the old session, whatever their browsers last said.
    s.status("down")
    s.status("live", "kvs-2")
    assert sorted(s.joined()) == ["viewer-a", "viewer-a", "viewer-b", "viewer-b"]
    # `live` again for the same session - the answer to a keepalive - is not
    # a reason to join anyone.
    s.status("live", "kvs-2")
    assert len(s.joined()) == 4


def test_after_a_restart_a_viewer_that_already_has_a_picture_is_not_joined_again(s: Doorbell) -> None:
    # Nobody knows the call; the browser renews a session it had.
    assert s.renew("viewer-a", "u1", connected=True, adoption=TAKING_BACK) is True
    assert s.count("request") == 1, "the doorbell is asked, and answers live"
    s.status("live", "kvs-7")
    assert s.joined() == []
    # A second, new viewer is joined as usual.
    s.open("viewer-b", "u2", "Ben")
    s.renew("viewer-b", "u2", connected=False)
    assert s.joined() == ["viewer-b"]


def test_a_renewal_is_refused_for_a_session_that_is_not_the_callers_or_with_nothing_to_open_it_with(
    s: Doorbell,
) -> None:
    s.open("viewer-a", "u1")
    assert s.renew("viewer-a", "u2", connected=False, adoption=TAKING_BACK) is False
    assert s.renew("viewer-z", "u1", connected=False) is False
    assert s.belongs_to("viewer-a", "u1") is True
    assert s.belongs_to("viewer-a", "u2") is False


def test_a_session_that_never_says_a_word_or_goes_silent_ends(s: Doorbell) -> None:
    s.open("viewer-a", "u1")
    s.open("viewer-b", "u2")
    s.renew("viewer-b", "u2", connected=True)
    s.tick(FIRST_WORD)
    assert s.ended() == [("ended", "viewer-a", "never-connected")]
    s.tick(SILENCE - FIRST_WORD)
    assert s.ended()[-1] == ("ended", "viewer-b", "silent")
    assert s.count() == 0


def test_a_closed_socket_gets_a_grace_and_coming_back_inside_it_keeps_the_session(s: Doorbell) -> None:
    s.open("viewer-a", "u1")
    s.open("viewer-b", "u2")
    s.renew("viewer-a", "u1", "first", connected=True)
    s.renew("viewer-b", "u2", "second", connected=True)
    s.change(lambda c: c.socket_closed("first"))
    s.change(lambda c: c.socket_closed("second"))
    s.tick(SOCKET_GRACE - 0.5)
    s.renew("viewer-a", "u1", connected=True)
    s.tick(0.5)
    assert s.belongs_to("viewer-a", "u1") is True
    assert s.belongs_to("viewer-b", "u2") is False
    assert s.ended() == [("ended", "viewer-b", "socket-closed")]


def test_a_call_that_ended_with_viewers_waiting_is_asked_for_again_but_not_in_a_loop(s: Doorbell) -> None:
    s.open("viewer-a")
    s.renew("viewer-a", connected=True)
    assert s.count("request") == 1
    # Moments after the ask: the doorbell may have found it cannot run a call.
    s.status("ended")
    assert s.count("request") == 1
    s.tick(RESTART_GAP)
    s.renew("viewer-a", connected=True)
    s.status("ended")
    assert s.count("request") == 2
    # Whatever its browser last said, its picture went with the call.
    s.status("live", "kvs-9")
    assert s.joined() == ["viewer-a"]


def test_live_is_told_to_the_browsers_only_when_it_changes(s: Doorbell) -> None:
    s.open("viewer-a")
    s.status("live", "kvs-1")
    s.status("live", "kvs-1")
    s.status("down")
    assert [c for c in s.calls if c[0] == "live"] == [("live", True), ("live", False)]
    assert s.call is not None
    assert s.call.live is False


def test_status_from_a_doorbell_nobody_here_is_watching_changes_nothing(s: Doorbell) -> None:
    s.status("live", "kvs-1")
    s.status("ended")
    assert s.calls == []
    assert s.call is None


def test_someone_removed_loses_every_session_at_once_the_doorbell_deleted_loses_the_call_silently(
    s: Doorbell,
) -> None:
    s.open("viewer-a", "u1")
    s.open("viewer-b", "u1")
    s.open("viewer-c", "u2")
    s.change(lambda c: c.end_sessions_of("u1"))
    assert s.count() == 1
    s.change(lambda c: c.forget())
    assert s.count() == 0
    s.tick(LINGER * 2)
    assert s.count("end") == 0, "there is no doorbell left to tell"
    assert [f"{c[1]}:{c[2]}" for c in s.ended()] == [
        "viewer-a:removed",
        "viewer-b:removed",
        "viewer-c:deleted",
    ]


def test_a_join_that_fails_is_tried_again_on_a_later_renewal() -> None:
    attempts: list[str] = []
    fail = True

    def join(client: str) -> None:
        attempts.append(client)
        if fail:
            raise LookupError("no session yet")

    t = Doorbell(join=join)
    t.open("viewer-a")
    t.status("live", "kvs-1")
    with pytest.raises(LookupError):
        t.renew("viewer-a", connected=False)
    fail = False
    t.tick(REJOIN_GAP)
    t.renew("viewer-a", connected=False)
    assert attempts == ["viewer-a", "viewer-a"]


# What is new here.


def test_a_join_still_in_hand_holds_off_another_until_it_comes_back_or_has_gone_with_its_copy() -> None:
    # A join that never comes back: the copy making it went down.
    s = Doorbell()
    s.open("viewer-a")
    s.status("live", "kvs-1")
    s.renew("viewer-a", connected=False)
    assert s.call is not None
    session = s.call.sessions["viewer-a"]
    session.joining_since = s.now  # as if join_done never came
    s.tick(REJOIN_GAP)
    s.renew("viewer-a", connected=False)
    assert s.joined() == ["viewer-a"], "still in hand"
    s.tick(JOIN_LASTS - REJOIN_GAP)
    s.renew("viewer-a", connected=False)
    assert s.joined() == ["viewer-a", "viewer-a"], "gone with its copy"


def test_join_done_from_an_older_attempt_does_not_clear_a_newer_one() -> None:
    call = Call(doorbell=DOORBELL, device_id=DEVICE, channel_arn=CHANNEL)
    c = Change(call, START)
    c.open(DOORBELL, TAKING_BACK, client_id="viewer-a", user_id="u1", name="Ana")
    assert c.call is not None
    c.call.sessions["viewer-a"].joining_since = START + 5
    c.join_done("viewer-a", START)
    assert c.call.sessions["viewer-a"].joining_since == START + 5
    c.join_done("viewer-a", START + 5)
    assert c.call.sessions["viewer-a"].joining_since is None


def test_the_keepalive_is_a_minute_after_the_last_ask(s: Doorbell) -> None:
    # Node's ran every minute from the start; a restart asked for in between
    # moves it here, which meets the doorbell's deadline the same.
    s.open("viewer-a")
    s.renew("viewer-a", connected=True)
    s.tick(RESTART_GAP)
    s.status("ended")
    assert s.count("request") == 2
    for _ in range(2):
        s.renew("viewer-a", connected=True)
        s.tick(KEEPALIVE / 2 - 0.5)
    assert s.count("request") == 2
    s.renew("viewer-a", connected=True)
    s.tick(1)
    assert s.count("request") == 3


def test_reissue_keeps_a_session_for_its_owner_only(s: Doorbell) -> None:
    s.open("viewer-a", "u1")
    s.tick(FIRST_WORD - 1)
    # Not ready yet: another first word's time.
    assert s.change(lambda c: c.reissue("viewer-a", "u1")) is True
    s.tick(FIRST_WORD - 1)
    assert s.belongs_to("viewer-a", "u1")
    s.renew("viewer-a", "u1", connected=True)
    s.tick(SILENCE - 1)
    # Ready: another silence's time.
    assert s.change(lambda c: c.reissue("viewer-a", "u1")) is True
    s.tick(SILENCE - 1)
    assert s.belongs_to("viewer-a", "u1")
    assert s.change(lambda c: c.reissue("viewer-a", "u2")) is False
    assert s.change(lambda c: c.reissue("viewer-z", "u1")) is False


def test_taking_back_is_refused_when_the_call_is_full(s: Doorbell) -> None:
    for n in range(MAX_VIEWERS):
        s.open(f"viewer-{n}", f"u{n}")
    assert s.renew("viewer-z", "u9", connected=True, adoption=TAKING_BACK) is False
    assert s.count() == MAX_VIEWERS


def test_taking_back_without_a_name_says_someone(s: Doorbell) -> None:
    nameless = Adoption(device_id=DEVICE, channel_arn=CHANNEL, name=None)
    assert s.renew("viewer-a", "u1", connected=True, adoption=nameless) is True
    assert viewers_of(s.call) == [{"userId": "u1", "name": "Someone"}]


def test_who_is_watching_keeps_the_first_place_and_the_last_name(s: Doorbell) -> None:
    s.open("viewer-a", "u1", "Ana")
    s.open("viewer-b", "u2", "Ben")
    s.open("viewer-c", "u1", "Ana B.")
    assert viewers_of(s.call) == [{"userId": "u1", "name": "Ana B."}, {"userId": "u2", "name": "Ben"}]


def test_next_due_is_the_soonest_expiry_or_keepalive_or_the_linger(s: Doorbell) -> None:
    assert next_due(None) is None
    s.open("viewer-a")
    assert next_due(s.call) == START + FIRST_WORD
    s.renew("viewer-a", connected=True)
    assert next_due(s.call) == START + KEEPALIVE
    s.leave("viewer-a")
    assert next_due(s.call) == START + LINGER


def test_a_call_survives_the_round_trip_and_a_broken_one_reads_as_none(s: Doorbell) -> None:
    s.open("viewer-a")
    s.status("live", "kvs-1")
    s.renew("viewer-a", "u1", "socket-x", connected=True)
    assert s.call is not None
    assert loads(dumps(s.call)) == s.call
    assert loads(None) is None
    for broken in ("", "{", "[]", '{"doorbell":"d1"}', '{"sessions":{"a":{"what":1}}}', "null"):
        assert loads(broken) is None, broken
