"""Live view (module 9), in-process, with a real database: the routes, the
call shell wired to the doorbell, the screens and KVS, the two turns, and
the sweep that runs their timers.

The contract tests pin what Node answers. These add what they can't see
from outside: what the doorbell is told and when, what each screen hears,
the joins made, what is noted on the doorbell, and time passing. KVS is a
stand-in; the shared state is this process's memory (one copy), and the
clock is the tests' own.
"""

import re
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any, cast

import pytest
from botocore.exceptions import ClientError
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.database import Database

from porchlight import liveview
from porchlight.liveview._routes import (
    NEEDS_UPDATE,
    NO_CHANNEL,
    NO_HARDWARE,
    NOT_CONFIGURED,
    NOT_STARTED,
    OPEN_AGAIN,
)
from porchlight.liveview._sessions import FIRST_WORD, LINGER, TOO_MANY
from porchlight.liveview._sweep import sweep_if_ours
from porchlight.liveview._turns import RECORDING_LASTS, TALK_LASTS
from porchlight.shared import state as shared_state
from porchlight.shared.http import BUSY
from porchlight.shared.redis import CallStatus
from porchlight.shared.resources import Resources
from porchlight.shared.state import MemoryState, StateUnavailable
from tests.helpers import (
    VIDEO,
    FakeNetwork,
    HeardNews,
    HeardOrders,
    Porch,
    RecordingLink,
    SignedInAs,
    StandInVideo,
    a_person,
    a_porch,
    channel_of,
    new_caller,
    resources_of,
    running,
    settings,
)

CLIENT_ID = re.compile(r"^viewer-[0-9a-f]{18}$")


class Clock:
    """The time as the shared state and everything under it sees it, moved on by hand."""

    def __init__(self) -> None:
        self.ahead = 0.0

    def time(self) -> float:
        return time.time() + self.ahead

    def monotonic(self) -> float:
        return time.monotonic() + self.ahead

    def forward(self, seconds: float) -> None:
        self.ahead += seconds


@dataclass
class Parts:
    news: HeardNews = field(default_factory=HeardNews)
    orders: HeardOrders = field(default_factory=HeardOrders)
    link: RecordingLink = field(default_factory=RecordingLink)
    video: StandInVideo = field(default_factory=StandInVideo)
    clock: Clock = field(default_factory=Clock)


@pytest.fixture
def parts(monkeypatch: pytest.MonkeyPatch) -> Parts:
    made = Parts()
    monkeypatch.setattr(shared_state, "time", made.clock)

    # Every way to KVS (the routes, the screens, the joins) goes through this.
    def stand_in(r: Resources) -> StandInVideo:
        return made.video

    monkeypatch.setattr("porchlight.liveview._video._video", stand_in)
    return made


@pytest.fixture
def app(mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, parts: Parts) -> Iterator[TestClient]:
    with running(
        settings(mongodb_uri, **VIDEO),
        network,
        signed_in,
        news=parts.news,
        orders=parts.orders,
        link=parts.link,
    ) as client:
        yield client


def a_callable_porch(db: Database[dict[str, Any]], **fields: Any) -> Porch:
    """A doorbell that is online and runs porchlight-call."""
    values: dict[str, Any] = {
        "connected": True,
        "presence": {"via": "iot", "version": 1, "at": datetime.now(UTC)},
        "firmware": {"version": "ut-1.0", "kvsCall": True},
        **fields,
    }
    return a_porch(db, **values)


def mine(db: Database[dict[str, Any]], signed_in: SignedInAs, **fields: Any) -> Porch:
    porch = a_callable_porch(db, **fields)
    a_person(db, porch, user_id=signed_in.caller.user_id, name="Lior")
    return porch


def as_someone_else(db: Database[dict[str, Any]], signed_in: SignedInAs, porch: Porch, name: str) -> ObjectId:
    """Switches the caller to another person on the doorbell; their id."""
    signed_in.caller = new_caller()
    return a_person(db, porch, user_id=signed_in.caller.user_id, name=name, role="member")


def r_of(app: TestClient) -> Resources:
    return resources_of(app)


def call[T](app: TestClient, work: Callable[[], Awaitable[T]]) -> T:
    portal = app.portal
    assert portal is not None
    return portal.call(work)


def settle(app: TestClient) -> None:
    call(app, r_of(app).background.idle)


def sweep(app: TestClient) -> None:
    call(app, lambda: sweep_if_ours(r_of(app)))
    settle(app)


def live(app: TestClient, porch: Porch, body: object = None) -> Any:
    return app.post(f"/api/devices/{porch.id}/live", json=body)


def told(parts: Parts, porch: Porch, kind: str) -> list[dict[str, Any]]:
    return [frame for doorbell, frame in parts.news.told if doorbell == porch.id and frame["type"] == kind]


def sent(parts: Parts, porch: Porch, kind: str) -> list[dict[str, Any]]:
    return [m for m in parts.link.to(porch.device_id) if m["type"] == kind]


# The way in.


def test_the_way_in_opens_a_session_and_asks_the_doorbell_for_its_call(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)

    answer = live(app, porch)

    assert answer.status_code == 200
    body = answer.json()
    assert list(body) == [
        "via",
        "clientId",
        "url",
        "iceServers",
        "expiresAt",
        "deviceOnline",
        "callLive",
        "viewers",
        "talkingUserId",
    ]
    assert body["via"] == "kvs"
    assert CLIENT_ID.match(body["clientId"])
    assert body["url"].endswith(body["clientId"])
    assert body["iceServers"][0] == {"urls": "stun:stun.kinesisvideo.eu-west-1.amazonaws.com:443"}
    assert body["expiresAt"] == "2026-12-29T12:02:00.000Z"
    assert body["deviceOnline"] is True
    assert body["callLive"] is False
    assert body["viewers"] == [{"userId": str(signed_in.caller.user_id), "name": "Lior"}]
    assert body["talkingUserId"] is None

    # Its channel was made, and noted on the doorbell for next time.
    assert parts.video.ensured == [porch.device_id]
    assert parts.video.granted == [(channel_of(porch.device_id), body["clientId"])]
    stored = db["devices"].find_one({"_id": porch.id})
    assert stored is not None
    assert stored["video"]["channelArn"] == channel_of(porch.device_id)

    assert sent(parts, porch, "viewer-requested") == [
        {
            "type": "viewer-requested",
            "peer": "kvs",
            "video": {
                "channel": f"porchlight-{porch.device_id}",
                "region": "eu-west-1",
                "credentialsEndpoint": "credentials.iot.example",
                "roleAlias": "porchlight-test-video",
            },
        }
    ]
    assert told(parts, porch, "viewers") == [{"type": "viewers", "viewers": body["viewers"]}]

    # A warm call costs no lookup.
    live(app, porch)
    assert parts.video.ensured == [porch.device_id]


def test_the_way_in_is_refused_with_nodes_words(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    old = mine(db, signed_in, firmware={"version": "ut-0.9"})
    assert live(app, old).json() == {"error": NEEDS_UPDATE}
    assert live(app, old).status_code == 409

    bare = a_porch(db, deviceId=None)
    a_person(db, bare, user_id=signed_in.caller.user_id)
    answer = live(app, bare)
    assert (answer.status_code, answer.json()) == (409, {"error": NO_HARDWARE})

    nobodys = a_callable_porch(db)
    assert live(app, nobodys).status_code == 404

    porch = mine(db, signed_in)
    parts.video.failing_ensure = RuntimeError("KVS is away")
    answer = live(app, porch)
    assert (answer.status_code, answer.json()) == (503, {"error": NO_CHANNEL})

    parts.video.failing_ensure = None
    parts.video.failing_grant = RuntimeError("KVS is away")
    answer = live(app, porch)
    assert (answer.status_code, answer.json()) == (503, {"error": NOT_STARTED})
    assert sent(parts, porch, "viewer-requested") == [], "nothing is asked of a doorbell nobody can watch"


def test_without_kvs_set_up_there_is_no_live_view(
    mongodb_uri: str, network: FakeNetwork, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = mine(db, signed_in)
    with running(settings(mongodb_uri), network, signed_in) as client:
        for answer in (
            live(client, porch),
            client.post(f"/api/devices/{porch.id}/talk", json={}),
            client.request("DELETE", f"/api/devices/{porch.id}/talk", json={}),
        ):
            assert (answer.status_code, answer.json()) == (503, {"error": NOT_CONFIGURED})


def test_a_channel_kvs_says_is_gone_is_forgotten_so_the_next_try_makes_one(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in, video={"channelArn": channel_of("deleted-by-hand"), "streamArn": "x"})
    parts.video.failing_grant = ClientError(
        {"Error": {"Code": "ResourceNotFoundException", "Message": "no channel"}},
        "GetSignalingChannelEndpoint",
    )

    assert live(app, porch).status_code == 503

    stored = db["devices"].find_one({"_id": porch.id})
    assert stored is not None
    assert stored["video"] is None
    parts.video.failing_grant = None
    assert live(app, porch).status_code == 200
    assert parts.video.ensured == [porch.device_id]


def test_a_fourth_viewer_is_told_the_call_is_full_before_anything_is_signed(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    for _ in range(3):
        assert live(app, porch).status_code == 200
    as_someone_else(db, signed_in, porch, "Ben")

    answer = live(app, porch)

    assert (answer.status_code, answer.json()) == (409, {"error": TOO_MANY, "full": True})
    assert len(parts.video.granted) == 3


def test_asking_again_with_ones_own_client_id_is_a_fresh_url_for_the_same_session(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    first = live(app, porch).json()["clientId"]
    asks = len(sent(parts, porch, "viewer-requested"))

    again = live(app, porch, {"clientId": first}).json()

    assert again["clientId"] == first
    assert len(again["viewers"]) == 1
    assert len(sent(parts, porch, "viewer-requested")) == asks, "the same viewer: nothing new to ask"

    # Somebody else's client ID is nobody's to take over: a new session.
    as_someone_else(db, signed_in, porch, "Ben")
    theirs = live(app, porch, {"clientId": first}).json()
    assert theirs["clientId"] != first
    assert sorted(v["name"] for v in theirs["viewers"]) == ["Ben", "Lior"]


# The call, as the doorbell and the screens see it.


def test_a_viewer_is_joined_once_the_doorbell_is_live_and_its_browser_says_watching(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    client_id = live(app, porch).json()["clientId"]
    r = r_of(app)
    user = signed_in.caller.user_id

    call(app, lambda: liveview.call_status(r, porch.id, {"state": "live", "session": "kvs-1"}))
    assert call(app, lambda: liveview.renew(r, porch.id, client_id, user, "socket-1", connected=False))
    settle(app)

    assert parts.video.joined == [(channel_of(porch.device_id), client_id)]
    assert told(parts, porch, "call-live") == [{"type": "call-live", "live": True}]
    # Node's screens still hear it, until it stops.
    assert parts.orders.given == [CallStatus(doorbell=porch.id, state="live", session="kvs-1")]
    assert live(app, porch, {"clientId": client_id}).json()["callLive"] is True


def test_a_join_that_fails_is_let_go_so_a_later_renewal_tries_again(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    client_id = live(app, porch).json()["clientId"]
    r = r_of(app)
    user = signed_in.caller.user_id
    parts.video.failing_join = RuntimeError("no session yet")

    call(app, lambda: liveview.call_status(r, porch.id, {"state": "live", "session": "kvs-1"}))
    call(app, lambda: liveview.renew(r, porch.id, client_id, user, "socket-1", connected=False))
    settle(app)
    parts.video.failing_join = None
    parts.clock.forward(6)
    call(app, lambda: liveview.renew(r, porch.id, client_id, user, "socket-1", connected=False))
    settle(app)

    assert parts.video.joined == [(channel_of(porch.device_id), client_id)]


def test_a_status_that_isnt_one_goes_nowhere_and_redis_away_loses_only_that_one(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    live(app, porch)
    r = r_of(app)

    for frame in ({"state": "ringing"}, {"state": 1}, {}):
        call(app, partial(liveview.call_status, r, porch.id, frame))
    assert parts.orders.given == []
    call(app, lambda: liveview.call_status(r, porch.id, {"state": "live", "session": "x" * 65}))
    assert parts.orders.given == [CallStatus(doorbell=porch.id, state="live", session=None)]

    r.state = Unavailable()
    call(app, lambda: liveview.call_status(r, porch.id, {"state": "down"}))  # logged, not raised


def test_a_viewer_who_never_says_a_word_is_gone_and_the_call_ends_after_the_linger(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    live(app, porch)

    parts.clock.forward(FIRST_WORD + 1)
    sweep(app)
    assert told(parts, porch, "viewers")[-1] == {"type": "viewers", "viewers": []}
    assert sent(parts, porch, "call-end") == []

    parts.clock.forward(LINGER)
    sweep(app)
    assert sent(parts, porch, "call-end") == [{"type": "call-end"}]
    assert call(app, lambda: liveview.where_things_stand(r_of(app), porch.id))["viewers"] == []


def test_a_call_ending_for_a_doorbell_that_is_away_tells_it_nothing(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    live(app, porch)
    db["devices"].update_one({"_id": porch.id}, {"$set": {"connected": False}})

    parts.clock.forward(FIRST_WORD + LINGER + 1)
    sweep(app)
    sweep(app)

    assert sent(parts, porch, "call-end") == []


def test_the_sweep_drops_what_isnt_one_of_its_own(app: TestClient) -> None:
    r = r_of(app)
    call(app, lambda: r.state.schedule("bogus:1", 1.0))
    call(app, lambda: r.state.schedule("call:not-an-id", 1.0))

    sweep(app)

    assert call(app, lambda: r.state.due(2.0, limit=10)) == []


# Talking.


def test_talking_is_last_press_wins_and_only_the_holder_lets_go(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    liors_caller = signed_in.caller
    lior = liors_caller.user_id
    liors = live(app, porch).json()["clientId"]
    talk = f"/api/devices/{porch.id}/talk"

    answer = app.post(talk, json={})
    assert (answer.status_code, answer.json()) == (400, {"error": OPEN_AGAIN})

    assert app.post(talk, json={"identity": liors}).json() == {
        "talkingUserId": str(lior),
        "alreadyHeld": False,
    }
    assert app.post(talk, json={"identity": liors}).json() == {
        "talkingUserId": str(lior),
        "alreadyHeld": True,
    }
    assert told(parts, porch, "talk-floor") == [{"type": "talk-floor", "userId": str(lior)}]

    ben = as_someone_else(db, signed_in, porch, "Ben")
    bens = live(app, porch).json()["clientId"]
    assert app.post(talk, json={"identity": liors}).status_code == 400, "not his session"
    assert app.post(talk, json={"identity": bens}).json() == {"talkingUserId": str(ben), "alreadyHeld": False}

    # Lior's late release can't silence Ben.
    signed_in.caller = liors_caller
    assert app.request("DELETE", talk, json={"identity": liors}).json() == {
        "released": False,
        "talkingUserId": str(ben),
    }
    assert told(parts, porch, "talk-floor")[-1] == {"type": "talk-floor", "userId": str(ben)}


def test_the_holder_letting_go_tells_every_screen(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    identity = live(app, porch).json()["clientId"]
    talk = f"/api/devices/{porch.id}/talk"
    app.post(talk, json={"identity": identity})

    assert app.request("DELETE", talk, json={"identity": "viewer-" + "0" * 18}).json()["released"] is False
    assert app.request("DELETE", talk, json={"identity": identity}).json() == {
        "released": True,
        "talkingUserId": None,
    }
    assert told(parts, porch, "talk-floor")[-1] == {"type": "talk-floor", "userId": None}


def test_a_turn_nobody_renews_runs_out(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    identity = live(app, porch).json()["clientId"]
    app.post(f"/api/devices/{porch.id}/talk", json={"identity": identity})
    app.post(f"/api/devices/{porch.id}/record")

    parts.clock.forward(TALK_LASTS + 1)
    sweep(app)
    assert told(parts, porch, "talk-floor")[-1] == {"type": "talk-floor", "userId": None}
    assert told(parts, porch, "record-floor")[-1]["recorder"] is not None

    parts.clock.forward(RECORDING_LASTS - TALK_LASTS)
    sweep(app)
    assert told(parts, porch, "record-floor")[-1] == {"type": "record-floor", "recorder": None}
    stand = call(app, lambda: liveview.where_things_stand(r_of(app), porch.id))
    assert (stand["talker"], stand["recorder"]) == (None, None)


def test_a_viewer_whose_session_ends_stops_talking_but_not_on_their_other_screen(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    phone = live(app, porch).json()["clientId"]
    laptop = live(app, porch).json()["clientId"]
    r = r_of(app)
    user = signed_in.caller.user_id
    app.post(f"/api/devices/{porch.id}/talk", json={"identity": laptop})

    call(app, lambda: liveview.leave(r, porch.id, phone, user))
    assert call(app, lambda: liveview.where_things_stand(r, porch.id))["talker"] == str(user)

    call(app, lambda: liveview.leave(r, porch.id, laptop, user))
    assert call(app, lambda: liveview.where_things_stand(r, porch.id))["talker"] is None


def test_the_doorbell_going_away_takes_the_turn_with_it(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    identity = live(app, porch).json()["clientId"]
    app.post(f"/api/devices/{porch.id}/talk", json={"identity": identity})
    r = r_of(app)

    call(app, lambda: liveview.doorbell_gone(r, porch.id))
    call(app, lambda: liveview.doorbell_gone(r, porch.id))

    assert told(parts, porch, "talk-floor")[1:] == [{"type": "talk-floor", "userId": None}]


# Recording.


def test_recording_is_first_press_holds(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    liors_caller = signed_in.caller
    lior = liors_caller.user_id
    record = f"/api/devices/{porch.id}/record"
    held = {"userId": str(lior), "name": "Lior"}

    assert app.post(record).json() == {"recorder": held}
    assert app.post(record).json() == {"recorder": held}, "a retry is a yes"
    assert told(parts, porch, "record-floor") == [{"type": "record-floor", "recorder": held}]

    as_someone_else(db, signed_in, porch, "Ben")
    answer = app.post(record)
    assert (answer.status_code, answer.json()) == (
        409,
        {"error": "Lior is already recording", "recorder": held},
    )
    assert app.delete(record).json() == {"released": False}

    signed_in.caller = liors_caller
    assert app.delete(record).json() == {"released": True}
    assert told(parts, porch, "record-floor")[-1] == {"type": "record-floor", "recorder": None}


def test_a_recorder_without_a_name_is_someone_else(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = mine(db, signed_in)
    db["users"].update_one({"_id": signed_in.caller.user_id}, {"$unset": {"name": ""}})
    app.post(f"/api/devices/{porch.id}/record")
    as_someone_else(db, signed_in, porch, "Ben")

    assert app.post(f"/api/devices/{porch.id}/record").json()["error"] == "Someone else is already recording"


def test_a_screen_closing_stops_its_recording_and_its_talking_unless_still_here(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    identity = live(app, porch).json()["clientId"]
    user = signed_in.caller.user_id
    r = r_of(app)
    app.post(f"/api/devices/{porch.id}/talk", json={"identity": identity})
    app.post(f"/api/devices/{porch.id}/record")

    call(app, lambda: liveview.screen_gone(r, porch.id, user, still_here=True))
    stand = call(app, lambda: liveview.where_things_stand(r, porch.id))
    assert (stand["talker"], stand["recorder"]) == (str(user), None)

    call(app, lambda: liveview.screen_gone(r, porch.id, user, still_here=False))
    assert call(app, lambda: liveview.where_things_stand(r, porch.id))["talker"] is None


# Redis away.


class Unavailable(MemoryState):
    """Shared state that can't be reached."""

    async def read(self, name: str) -> str | None:
        raise StateUnavailable("Redis: away")

    def locked(self, name: str) -> Any:
        raise StateUnavailable("Redis: away")


def test_redis_away_is_a_moment_to_wait_not_a_failure(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs, parts: Parts
) -> None:
    porch = mine(db, signed_in)
    r_of(app).state = Unavailable()

    for answer in (
        live(app, porch),
        app.post(f"/api/devices/{porch.id}/record"),
        app.delete(f"/api/devices/{porch.id}/record"),
    ):
        assert (answer.status_code, answer.json()) == (503, {"error": BUSY})
    assert sent(parts, porch, "viewer-requested") == []


def test_where_things_stand_for_a_screen_that_opens(
    app: TestClient, db: Database[dict[str, Any]], signed_in: SignedInAs
) -> None:
    porch = mine(db, signed_in)
    r = r_of(app)
    assert call(app, lambda: liveview.where_things_stand(r, porch.id)) == {
        "recorder": None,
        "talker": None,
        "viewers": [],
        "callLive": False,
    }
    live(app, porch)
    app.post(f"/api/devices/{porch.id}/record")
    stand = call(app, lambda: liveview.where_things_stand(r, porch.id))
    assert stand["viewers"] == [{"userId": str(signed_in.caller.user_id), "name": "Lior"}]
    assert cast(dict[str, Any], stand["recorder"])["name"] == "Lior"


def test_the_shared_state_is_this_processs_memory_without_redis(app: TestClient) -> None:
    assert isinstance(r_of(app).state, MemoryState)
