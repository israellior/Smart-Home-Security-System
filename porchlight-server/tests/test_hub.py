"""What a copy hears on Redis and passes to its screens (shared/redis.py):
news and orders read as Node's news.js and orders.js read them, what is
dropped, and the Hub that hands them on in this process.
"""

import asyncio
import json
import logging

import pytest
from bson import ObjectId

from porchlight.shared.redis import (
    MAX_MESSAGE_BYTES,
    CallStatus,
    DoorbellPresence,
    EndMember,
    EndUser,
    ForgetDoorbell,
    Hub,
    LinkReading,
    LocalNews,
    LocalOrders,
    Order,
    order_message,
    read_news,
    read_order,
)

DOORBELL = ObjectId()
USER = ObjectId()


def test_news_is_a_doorbell_and_a_frame_with_a_type() -> None:
    message = json.dumps({"doorbell": str(DOORBELL), "frame": {"type": "event", "event": {"id": "e1"}}})
    assert read_news(message) == (str(DOORBELL), {"type": "event", "event": {"id": "e1"}})
    assert read_news(message.encode()) == (str(DOORBELL), {"type": "event", "event": {"id": "e1"}})


@pytest.mark.parametrize(
    "message",
    [
        "not json",
        "[]",
        "null",
        json.dumps({"frame": {"type": "event"}}),
        json.dumps({"doorbell": 1, "frame": {"type": "event"}}),
        json.dumps({"doorbell": "d1"}),
        json.dumps({"doorbell": "d1", "frame": []}),
        json.dumps({"doorbell": "d1", "frame": {"kind": "event"}}),
        json.dumps({"doorbell": "d1", "frame": {"type": 7}}),
        json.dumps({"doorbell": "d1", "frame": {"type": "event", "pad": "x" * MAX_MESSAGE_BYTES}}),
    ],
)
def test_what_isnt_news_is_dropped_and_said(message: str, caplog: pytest.LogCaptureFixture) -> None:
    assert read_news(message) is None
    assert "Live news: " in caplog.text


@pytest.mark.parametrize(
    "order",
    [
        EndMember(doorbell=DOORBELL, user=USER),
        EndUser(user=USER),
        EndUser(user=USER, reason="Account deleted"),
        ForgetDoorbell(doorbell=DOORBELL),
    ],
)
def test_the_orders_the_copies_carry_out_read_back_as_given(order: Order) -> None:
    assert read_order(json.dumps(order_message(order))) == order


def test_nodes_own_orders_are_left_to_it_without_a_word(caplog: pytest.LogCaptureFixture) -> None:
    for order in (
        DoorbellPresence(doorbell=DOORBELL, connected=True),
        LinkReading(doorbell=DOORBELL, rssi=-60, ssid="Home"),
        CallStatus(doorbell=DOORBELL, state="live", session="s-1"),
    ):
        assert read_order(json.dumps(order_message(order))) is None
    assert caplog.text == ""


@pytest.mark.parametrize(
    "message",
    [
        "not json",
        "[]",
        json.dumps({"order": "reboot", "doorbell": str(DOORBELL)}),
        json.dumps({"order": 1}),
        json.dumps({"order": "end-member", "doorbell": str(DOORBELL)}),
        json.dumps({"order": "end-member", "doorbell": "d1", "user": str(USER)}),
        json.dumps({"order": "end-member", "doorbell": str(DOORBELL).upper(), "user": str(USER)}),
        json.dumps({"order": "end-user"}),
        json.dumps({"order": "end-user", "user": str(USER), "reason": None}),
        json.dumps({"order": "end-user", "user": str(USER), "reason": ""}),
        json.dumps({"order": "end-user", "user": str(USER), "reason": 4}),
        json.dumps({"order": "end-user", "user": str(USER), "reason": "é" * 62}),
        json.dumps({"order": "forget-doorbell"}),
        json.dumps({"order": "forget-doorbell", "doorbell": "x" * MAX_MESSAGE_BYTES}),
    ],
)
def test_what_isnt_an_order_is_dropped_and_said(message: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert read_order(message) is None
    assert "Orders: " in caplog.text


def test_a_reason_is_as_long_as_a_close_frame_can_carry() -> None:
    longest = "é" * 61 + "a"  # 123 bytes
    assert read_order(json.dumps({"order": "end-user", "user": str(USER), "reason": longest})) == EndUser(
        user=USER, reason=longest
    )


def test_the_hub_hands_news_and_orders_to_every_listener_even_when_one_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    heard: list[object] = []

    async def broken_news(doorbell: str, frame: dict[str, object]) -> None:
        raise RuntimeError("a bug")

    async def news(doorbell: str, frame: dict[str, object]) -> None:
        heard.append((doorbell, frame))

    async def broken_orders(order: Order) -> None:
        raise RuntimeError("a bug")

    async def orders(order: Order) -> None:
        heard.append(order)

    async def scenario() -> None:
        hub = Hub()
        hub.listen(news=broken_news, orders=broken_orders)
        hub.listen(news=news, orders=orders)
        # Without Redis the modules tell the Hub straight away.
        await LocalNews(hub).tell(DOORBELL, {"type": "presence", "connected": True})
        await LocalOrders(hub).give(ForgetDoorbell(doorbell=DOORBELL))

    asyncio.run(scenario())

    assert heard == [
        (str(DOORBELL), {"type": "presence", "connected": True}),
        ForgetDoorbell(doorbell=DOORBELL),
    ]
    assert f"Live news for {DOORBELL} failed" in caplog.text
    assert "Order ForgetDoorbell failed" in caplog.text
