"""The screens' socket, /signal (module 9), in-process, with a real
database: the hello and its refusals, what a screen hears, a viewer's
`watching` and `leave`, a screen closing, the orders that close screens,
one screen's outbox, and two copies of the api sharing Redis.

The contract tests (contract-tests/tests/test_browser_socket.py) pin what a
browser sees from Node, through uvicorn. These add what they can't: the
server's own failures, the take-back of a session the server forgot, the
copies' shared parts. Sign-in is a stand-in: a token names a person.
"""

import asyncio
import json
import os
import secrets
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo.database import Database
from redis import Redis
from redis.exceptions import RedisError
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from porchlight import accounts
from porchlight.accounts import Caller
from porchlight.screens import _socket
from porchlight.screens._registry import OUTBOX, Screen
from porchlight.shared.redis import NEWS_CHANNEL, EndMember, EndUser, ForgetDoorbell
from porchlight.shared.resources import Resources
from porchlight.shared.state import StateUnavailable
from tests.helpers import (
    VIDEO,
    FakeNetwork,
    Porch,
    SignedInAs,
    StandInVideo,
    a_person,
    a_porch,
    resources_of,
    running,
    settings,
)

REDIS = os.environ.get("PORCHLIGHT_TEST_REDIS_URL", "redis://127.0.0.1:26379")
REQUIRE_REDIS = os.environ.get("PORCHLIGHT_TEST_REQUIRE_REDIS") == "1"


class Tokens:
    """Sign-in, stood in for: each token names a person, and one from
    `unreadable` is the server failing to check it."""

    def __init__(self) -> None:
        self.people: dict[str, ObjectId] = {}
        self.failing: set[str] = set()

    def of(self, user: ObjectId) -> str:
        made = f"token-{secrets.token_hex(4)}"
        self.people[made] = user
        return made

    def unreadable(self) -> str:
        made = f"token-{secrets.token_hex(4)}"
        self.failing.add(made)
        return made

    async def signed_in(self, r: Resources, token: str) -> Caller | None:
        if token in self.failing:
            raise RuntimeError("Cognito's keys couldn't be fetched")
        user = self.people.get(token)
        return Caller(user_id=user, auth_time=datetime.now(UTC)) if user is not None else None


@pytest.fixture
def tokens(monkeypatch: pytest.MonkeyPatch) -> Tokens:
    made = Tokens()
    monkeypatch.setattr(accounts, "signed_in", made.signed_in)
    return made


@pytest.fixture
def video(monkeypatch: pytest.MonkeyPatch) -> StandInVideo:
    made = StandInVideo()

    def stand_in(r: Resources) -> StandInVideo:
        return made

    monkeypatch.setattr("porchlight.liveview._video._video", stand_in)
    return made


@pytest.fixture
def app(
    mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, tokens: Tokens, video: StandInVideo
) -> Iterator[TestClient]:
    with running(settings(mongodb_uri, **VIDEO), network, signed_in) as client:
        yield client


def a_callable_porch(db: Database[dict[str, Any]]) -> Porch:
    return a_porch(
        db,
        connected=True,
        presence={"via": "iot", "version": 1, "at": datetime.now(UTC)},
        firmware={"version": "ut-1.0", "kvsCall": True},
    )


def hello(
    ws: WebSocketTestSession, token: str | None, porch: Porch | ObjectId | str, role: object = "browser"
) -> None:
    doorbell = porch.id if isinstance(porch, Porch) else porch
    frame: dict[str, object] = {"type": "hello", "role": role, "deviceId": str(doorbell)}
    if token is not None:
        frame["token"] = token
    ws.send_text(json.dumps(frame))


def closed(ws: WebSocketTestSession) -> tuple[int, str | None]:
    """How the server closed it, after whatever it said first."""
    while True:
        try:
            ws.receive_text()
        except WebSocketDisconnect as ended:
            return ended.code, ended.reason


def until(ws: WebSocketTestSession, kind: str) -> dict[str, Any]:
    """The next frame of this kind, skipping the rest."""
    while True:
        frame = cast(dict[str, Any], ws.receive_json())
        if frame["type"] == kind:
            return frame


def call[T](app: TestClient, work: Callable[[], Awaitable[T]]) -> T:
    portal = app.portal
    assert portal is not None
    return portal.call(work)


def r_of(app: TestClient) -> Resources:
    return resources_of(app)


def settle(app: TestClient) -> None:
    call(app, r_of(app).background.idle)


# The hello.


def test_a_member_is_let_in_with_where_things_stand(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens
) -> None:
    porch = a_callable_porch(db)
    user = a_person(db, porch)

    with app.websocket_connect("/signal") as ws:
        ws.send_text("not json")
        ws.send_text(json.dumps({"type": "watching", "clientId": "viewer-" + "0" * 18}))
        hello(ws, tokens.of(user), porch)
        assert ws.receive_json() == {
            "type": "hello-ok",
            "role": "browser",
            "deviceId": porch.device_id,
            "device": str(porch.id),
            "connected": True,
            "recorder": None,
            "talker": None,
            "viewers": [],
            "callLive": False,
            "rssi": None,
            "ssid": None,
        }
        ws.send_text(json.dumps({"type": "ping"}))
        assert ws.receive_json() == {"type": "pong"}


@pytest.mark.parametrize(
    ("given", "doorbell", "role", "error"),
    [
        (None, "mine", "browser", "A token is required"),
        ("", "mine", "browser", "A token is required"),
        ("nobody", "mine", "browser", "Invalid or expired token"),
        ("good", "not-an-id", "browser", "Device not found"),
        ("good", "someone else's", "browser", "Device not found"),
        ("good", "mine", "viewer", 'Unknown role "viewer"'),
        ("good", "mine", None, 'Unknown role "null"'),
    ],
)
def test_anyone_else_is_refused_for_good(
    app: TestClient,
    db: Database[dict[str, Any]],
    tokens: Tokens,
    given: str | None,
    doorbell: str,
    role: object,
    error: str,
) -> None:
    porch = a_callable_porch(db)
    user = a_person(db, porch)
    target = {"mine": porch, "someone else's": a_callable_porch(db)}.get(doorbell, doorbell)

    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user) if given == "good" else given, target, role)
        assert ws.receive_json() == {"type": "hello-error", "error": error}
        assert closed(ws) == (4002, "Unauthorized")


def test_a_doorbell_from_before_iot_core_is_told_it_is_the_wrong_way(app: TestClient) -> None:
    with app.websocket_connect("/signal") as ws:
        hello(ws, "pl_porch-1_secret", ObjectId(), role="device")
        assert ws.receive_json() == {"type": "hello-error", "error": "Doorbells connect through AWS IoT Core"}
        assert closed(ws) == (1008, "Doorbells connect through AWS IoT Core")


def test_the_server_failing_to_check_a_hello_is_try_again_not_a_refusal(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens
) -> None:
    porch = a_callable_porch(db)
    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.unreadable(), porch)
        assert closed(ws) == (1013, "Try again later")


def test_a_socket_that_says_nothing_is_closed(app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_socket, "HELLO_WITHIN", 0.2)
    with app.websocket_connect("/signal") as ws:
        assert closed(ws) == (4003, "No hello")


def test_redis_away_still_lets_a_screen_in(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens, monkeypatch: pytest.MonkeyPatch
) -> None:
    porch = a_callable_porch(db)
    user = a_person(db, porch)
    state = r_of(app).state

    async def away(*args: Any, **kwargs: Any) -> Any:
        raise StateUnavailable("Redis: away")

    for name in ("read", "mark", "unmark", "marked"):
        monkeypatch.setattr(state, name, away)

    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user), porch)
        frame = ws.receive_json()
        assert (frame["type"], frame["viewers"], frame["rssi"]) == ("hello-ok", [], None)


# What a screen hears.


def test_news_for_its_doorbell_reaches_a_screen_and_nothing_else_does(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens, signed_in: SignedInAs
) -> None:
    porch, other = a_callable_porch(db), a_callable_porch(db)
    user = a_person(db, porch, user_id=signed_in.caller.user_id, name="Lior")
    a_person(db, other, user_id=user)

    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user), porch)
        until(ws, "hello-ok")
        app.post(f"/api/devices/{other.id}/record")
        app.post(f"/api/devices/{porch.id}/record")
        assert ws.receive_json() == {
            "type": "record-floor",
            "recorder": {"userId": str(user), "name": "Lior"},
        }


def test_news_before_the_hello_ok_comes_after_it() -> None:
    sent: list[str] = []

    class Socket:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text)["type"])

        async def close(self, code: int, reason: str) -> None:
            sent.append(f"closed {code} {reason}")

    async def scenario() -> None:
        screen = Screen(doorbell=ObjectId(), user=ObjectId(), socket=cast(Any, Socket()))
        screen.send({"type": "event"})
        screen.greet({"type": "hello-ok"})
        screen.send({"type": "clip"})
        screen.close(4002, "Signed out")
        screen.send({"type": "too late"})
        await asyncio.wait_for(screen.write(), 2)

    asyncio.run(scenario())
    assert sent == ["hello-ok", "event", "clip", "closed 4002 Signed out"]


def test_a_screen_that_falls_too_far_behind_is_closed_to_start_again() -> None:
    sent: list[str] = []

    class Socket:
        async def send_text(self, text: str) -> None:
            sent.append(text)

        async def close(self, code: int, reason: str) -> None:
            sent.append(f"closed {code} {reason}")

    async def scenario() -> None:
        screen = Screen(doorbell=ObjectId(), user=ObjectId(), socket=cast(Any, Socket()))
        screen.greet({"type": "hello-ok"})
        for n in range(OUTBOX + 5):
            screen.send({"type": "event", "n": n})
        await asyncio.wait_for(screen.write(), 2)

    asyncio.run(scenario())
    assert sent == ["closed 1013 Too far behind"]


# A viewer's `watching` and `leave`.


def test_watching_renews_a_session_and_leaving_ends_it(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens, signed_in: SignedInAs, video: StandInVideo
) -> None:
    porch = a_callable_porch(db)
    user = a_person(db, porch, user_id=signed_in.caller.user_id)
    client_id = app.post(f"/api/devices/{porch.id}/live").json()["clientId"]

    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user), porch)
        assert len(until(ws, "hello-ok")["viewers"]) == 1
        ws.send_text(json.dumps({"type": "watching", "clientId": client_id, "connected": True}))
        ws.send_text(json.dumps({"type": "leave", "clientId": client_id}))
        assert until(ws, "viewers") == {"type": "viewers", "viewers": []}
    assert video.joined == []


def test_watching_a_session_the_server_forgot_takes_it_back_if_there_is_room(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens, video: StandInVideo
) -> None:
    porch = a_callable_porch(db)
    user = a_person(db, porch, name="Lior")
    client_id = "viewer-" + secrets.token_hex(9)

    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user), porch)
        until(ws, "hello-ok")
        ws.send_text(json.dumps({"type": "watching", "clientId": client_id, "connected": True}))
        assert until(ws, "viewers") == {"type": "viewers", "viewers": [{"userId": str(user), "name": "Lior"}]}
    # Its channel was made for it, as the way in makes one.
    assert video.ensured == [porch.device_id]


def test_watching_a_session_that_cant_be_taken_back_is_ended_once_per_while(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens
) -> None:
    porch = a_porch(db, firmware={"version": "ut-0.9"})  # takes no calls
    user = a_person(db, porch)
    client_id = "viewer-" + secrets.token_hex(9)

    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user), porch)
        until(ws, "hello-ok")
        for _ in range(3):
            ws.send_text(json.dumps({"type": "watching", "clientId": client_id, "connected": False}))
        ws.send_text(json.dumps({"type": "ping"}))
        frames = [ws.receive_json(), ws.receive_json()]
    assert frames == [{"type": "watch-ended", "clientId": client_id}, {"type": "pong"}]


def test_a_session_is_its_owners_alone(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens, signed_in: SignedInAs
) -> None:
    porch = a_callable_porch(db)
    owner = a_person(db, porch, user_id=signed_in.caller.user_id)
    other = a_person(db, porch, role="member")
    theirs = app.post(f"/api/devices/{porch.id}/live").json()["clientId"]

    with app.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(other), porch)
        until(ws, "hello-ok")
        ws.send_text(json.dumps({"type": "leave", "clientId": theirs}))
        ws.send_text(json.dumps({"type": "watching", "clientId": theirs, "connected": True}))
        assert until(ws, "watch-ended") == {"type": "watch-ended", "clientId": theirs}
    viewers = app.post(f"/api/devices/{porch.id}/live", json={"clientId": theirs}).json()["viewers"]
    assert viewers == [{"userId": str(owner), "name": "Lior"}]


# A screen closing.


def test_closing_a_screen_gives_its_turns_back_but_talking_stays_while_still_here(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens, signed_in: SignedInAs
) -> None:
    porch = a_callable_porch(db)
    user = a_person(db, porch, user_id=signed_in.caller.user_id)
    identity = app.post(f"/api/devices/{porch.id}/live").json()["clientId"]
    talk, record = f"/api/devices/{porch.id}/talk", f"/api/devices/{porch.id}/record"

    with app.websocket_connect("/signal") as phone:
        hello(phone, tokens.of(user), porch)
        until(phone, "hello-ok")
        with app.websocket_connect("/signal") as laptop:
            hello(laptop, tokens.of(user), porch)
            until(laptop, "hello-ok")
            app.post(talk, json={"identity": identity})
            app.post(record)
        assert until(phone, "talk-floor") == {"type": "talk-floor", "userId": str(user)}
        assert until(phone, "record-floor")["recorder"] is not None
        # The laptop closed: its recording is over, but the phone is still here.
        assert until(phone, "record-floor") == {"type": "record-floor", "recorder": None}
        assert app.post(talk, json={"identity": identity}).json()["alreadyHeld"] is True

    stand = app.post(f"/api/devices/{porch.id}/live", json={"clientId": identity}).json()
    assert stand["talkingUserId"] is None


# The orders.


def test_being_removed_closes_their_screens_and_ends_their_sessions(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens, signed_in: SignedInAs
) -> None:
    porch = a_callable_porch(db)
    user = a_person(db, porch, user_id=signed_in.caller.user_id)
    other = a_person(db, porch, role="member")
    app.post(f"/api/devices/{porch.id}/live")
    r = r_of(app)

    with app.websocket_connect("/signal") as theirs, app.websocket_connect("/signal") as watching:
        hello(theirs, tokens.of(user), porch)
        until(theirs, "hello-ok")
        hello(watching, tokens.of(other), porch)
        until(watching, "hello-ok")

        call(app, lambda: r.orders.give(EndMember(doorbell=porch.id, user=user)))

        assert closed(theirs) == (4002, "Removed from this doorbell")
        assert until(watching, "viewers") == {"type": "viewers", "viewers": []}


def test_signing_out_everywhere_closes_every_screen_of_theirs(
    app: TestClient, db: Database[dict[str, Any]], tokens: Tokens
) -> None:
    porch, other = a_callable_porch(db), a_callable_porch(db)
    user = a_person(db, porch)
    a_person(db, other, user_id=user)
    r = r_of(app)

    with app.websocket_connect("/signal") as one, app.websocket_connect("/signal") as two:
        hello(one, tokens.of(user), porch)
        until(one, "hello-ok")
        hello(two, tokens.of(user), other)
        until(two, "hello-ok")

        call(app, lambda: r.orders.give(EndUser(user=user, reason="Account deleted")))

        assert closed(one) == (4002, "Account deleted")
        assert closed(two) == (4002, "Account deleted")


def test_a_deleted_doorbells_call_and_reading_are_forgotten(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = a_callable_porch(db)
    a_person(db, porch, user_id=signed_in.caller.user_id)
    app.post(f"/api/devices/{porch.id}/live")
    r = r_of(app)
    call(
        app,
        lambda: r.state.write(
            f"link:{porch.id}", '{"rssi":-50,"ssid":"Home","at":1}', lasting=timedelta(minutes=1)
        ),
    )

    call(app, lambda: r.orders.give(ForgetDoorbell(doorbell=porch.id)))

    assert call(app, lambda: r.state.read(f"call:{porch.id}")) is None
    assert call(app, lambda: r.state.read(f"link:{porch.id}")) is None


# Two copies, one Redis.


def _redis_or_skip() -> Redis:
    client = Redis.from_url(REDIS, socket_timeout=3)  # pyright: ignore[reportUnknownMemberType]
    try:
        client.ping()  # pyright: ignore[reportUnknownMemberType]
    except RedisError, OSError:
        client.close()
        if REQUIRE_REDIS:
            raise
        pytest.skip(f"needs a Redis at {REDIS}: start the bench or set PORCHLIGHT_TEST_REDIS_URL")
    return client


def _listeners(client: Redis) -> int:
    answer = cast(list[Any], client.execute_command("PUBSUB", "SHARDNUMSUB", NEWS_CHANNEL))  # pyright: ignore[reportUnknownMemberType]
    return int(answer[1])


@pytest.fixture
def copies(
    mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, tokens: Tokens, video: StandInVideo
) -> Iterator[tuple[TestClient, TestClient]]:
    redis = _redis_or_skip()
    before = _listeners(redis)
    app_settings = settings(mongodb_uri, redis_url=SecretStr(REDIS), **VIDEO)
    with running(app_settings, network, signed_in) as one, running(app_settings, network, signed_in) as two:
        give_up = time.monotonic() + 5
        while _listeners(redis) < before + 2:
            assert time.monotonic() < give_up, "the copies never listened"
            time.sleep(0.05)
        yield one, two
    redis.close()


def test_news_told_on_one_copy_reaches_a_screen_on_another(
    copies: tuple[TestClient, TestClient], db: Database[dict[str, Any]], tokens: Tokens, signed_in: SignedInAs
) -> None:
    one, two = copies
    porch = a_callable_porch(db)
    user = a_person(db, porch, user_id=signed_in.caller.user_id, name="Lior")

    with two.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user), porch)
        until(ws, "hello-ok")
        one.post(f"/api/devices/{porch.id}/record")
        assert until(ws, "record-floor")["recorder"] == {"userId": str(user), "name": "Lior"}


def test_a_screen_on_another_copy_keeps_the_talk_turn_and_the_call_is_shared(
    copies: tuple[TestClient, TestClient], db: Database[dict[str, Any]], tokens: Tokens, signed_in: SignedInAs
) -> None:
    one, two = copies
    porch = a_callable_porch(db)
    user = a_person(db, porch, user_id=signed_in.caller.user_id)
    # The way in on one copy, the press on the other: one call.
    identity = one.post(f"/api/devices/{porch.id}/live").json()["clientId"]
    talk = f"/api/devices/{porch.id}/talk"

    with two.websocket_connect("/signal") as phone:
        hello(phone, tokens.of(user), porch)
        assert len(until(phone, "hello-ok")["viewers"]) == 1
        with one.websocket_connect("/signal") as laptop:
            hello(laptop, tokens.of(user), porch)
            until(laptop, "hello-ok")
            assert two.post(talk, json={"identity": identity}).json()["alreadyHeld"] is False
        # The laptop closed on one copy; the phone is still here on the other.
        settle(one)
        assert one.post(talk, json={"identity": identity}).json()["alreadyHeld"] is True

    # The test client cancels a socket's handler as it closes it, so the
    # closing is waited for here.
    settle(two)
    with one.websocket_connect("/signal") as last:
        hello(last, tokens.of(user), porch)
        assert until(last, "hello-ok")["talker"] is None, "the phone closed too, and was the last"


def test_an_order_given_on_one_copy_closes_a_screen_on_another(
    copies: tuple[TestClient, TestClient], db: Database[dict[str, Any]], tokens: Tokens
) -> None:
    one, two = copies
    porch = a_callable_porch(db)
    user = a_person(db, porch)
    r = r_of(one)

    with two.websocket_connect("/signal") as ws:
        hello(ws, tokens.of(user), porch)
        until(ws, "hello-ok")
        call(one, lambda: r.orders.give(EndMember(doorbell=porch.id, user=user)))
        assert closed(ws) == (4002, "Removed from this doorbell")
