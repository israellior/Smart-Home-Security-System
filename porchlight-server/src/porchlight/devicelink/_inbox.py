"""The inbox: everything the doorbells on IoT Core say, read from SQS by the
worker. Node's devicelink/inbox.js, rule for rule (module 8).

IoT Core's rules put each message there in an envelope they write themselves
(infra/terraform/iot.tf):

    {topic, receivedAt, clientId?, payload: <what arrived, base64>}

Who sent it comes from `topic` alone. The device policy lets a doorbell
publish only under its own name, and the doorbell's own JSON is sealed in
`payload`, so nothing it writes can stand in for a field IoT Core wrote.

Delivery is at least once. A message is deleted once it has been handled,
and one that wasn't comes back after the queue's visibility timeout, so
every handler is safe to run twice: the doorbell resends an alert nobody
acknowledged anyway. Every copy reads the same queue, and SQS hands each
message to one of them; nothing here needs to know how many there are.
(Node read it too, until module 8's switch on 2026-12-29.)

The reader is a Mediator (GoF): it knows which module each kind of message
belongs to, and the modules know nothing of the queue or of each other.
"""

import asyncio
import base64
import contextlib
import enum
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, cast

import boto3
from botocore.config import Config

from porchlight import doorbells, events, liveview, updates
from porchlight.doorbells import Doorbell, Presence
from porchlight.shared.database import (
    MISSING,
    js_date,
    js_finite,
    js_integer,
    js_round,
    js_string,
    js_truthy,
    now,
)
from porchlight.shared.doorbell_link import DEFAULT_REGION
from porchlight.shared.resources import Resources

if TYPE_CHECKING:
    from types_boto3_sqs import SQSClient

log = logging.getLogger(__name__)

MAX_MESSAGES = 10
WAIT_SECONDS = 20

PERISHABLE = frozenset({"link", "wifi-networks", "wifi-status", "call-status"})
"""Readings that mean nothing once old: a signal strength, the networks in
range, how a move is going, whether a call is up. Passed on fresh or not at
all: a message can sit in the queue while the worker restarts."""
PERISHABLE_AGE = timedelta(seconds=60)

SETTLE = timedelta(seconds=5)
"""A doorbell that drops and is back within a few seconds shouldn't be shown
offline in between, or have the microphone taken off whoever was talking. A
disconnect younger than this is put back for the rest of it, by which time
the reconnect, if there is one, has usually landed and made it stale. What
AWS recommends for these events."""

UP_TOPIC = re.compile(r"porchlight/([^/]+)/up/([^/]+)")
PRESENCE_TOPIC = re.compile(r"\$aws/events/presence/(connected|disconnected)/([^/]+)")

RECEIVE_BACKOFF_MAX = 60.0
PING_BACKOFF_MAX = 30.0


class Outcome(enum.Enum):
    DONE = "done"
    """Handled: delete it."""
    DROP = "drop"
    """Nothing to do with it, now or ever: delete it."""
    RETRY = "retry"
    """Failed in a way that may pass: keep it, and pause."""
    KEEP = "keep"
    """Not yet, or not ours to delete: leave it be."""


@dataclass(frozen=True)
class Message:
    body: str
    receipt: str


class Queue(Protocol):
    """The inbox's queue. An Adapter (GoF) over SQS: the reader sees these
    calls, and the tests hand it messages from memory."""

    @property
    def name(self) -> str: ...

    async def receive(self) -> list[Message]:
        """Up to ten messages, waiting up to twenty seconds for the first."""
        ...

    async def delete(self, messages: list[Message]) -> list[str]:
        """Deletes them; the codes of the ones SQS wouldn't."""
        ...

    async def postpone(self, message: Message, seconds: int) -> None:
        """Hides the message for `seconds` more, then it comes back."""
        ...


class SqsQueue:
    def __init__(self, client: SQSClient, url: str) -> None:
        self._client = client
        self._url = url

    @property
    def name(self) -> str:
        return self._url.rsplit("/", 1)[-1]

    async def receive(self) -> list[Message]:
        answer = await asyncio.to_thread(
            self._client.receive_message,
            QueueUrl=self._url,
            MaxNumberOfMessages=MAX_MESSAGES,
            WaitTimeSeconds=WAIT_SECONDS,
        )
        return [
            Message(body=found.get("Body", ""), receipt=found.get("ReceiptHandle", ""))
            for found in answer.get("Messages", [])
        ]

    async def delete(self, messages: list[Message]) -> list[str]:
        answer = await asyncio.to_thread(
            self._client.delete_message_batch,
            QueueUrl=self._url,
            Entries=[{"Id": str(i), "ReceiptHandle": message.receipt} for i, message in enumerate(messages)],
        )
        return [failure.get("Code", "") for failure in answer.get("Failed", [])]

    async def postpone(self, message: Message, seconds: int) -> None:
        await asyncio.to_thread(
            self._client.change_message_visibility,
            QueueUrl=self._url,
            ReceiptHandle=message.receipt,
            VisibilityTimeout=seconds,
        )


def sqs_queue(r: Resources) -> Queue | None:
    """The inbox for these settings; None without DEVICE_INBOX_URL."""
    url = r.settings.device_inbox_url
    if not url:
        return None
    # Stubs are installed for the services used, so the others' overloads are unknown.
    client: SQSClient = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "sqs",
        region_name=r.settings.aws_region or DEFAULT_REGION,
        # The read waits out the long poll, and a little more.
        config=Config(
            connect_timeout=5, read_timeout=WAIT_SECONDS + 10, retries={"mode": "standard", "max_attempts": 3}
        ),
    )
    return SqsQueue(client, url)


type Handler = Callable[[Doorbell, dict[str, Any], datetime], Awaitable[None]]


class Inbox:
    """Reads the queue until told to stop. `clock` stands in for the time, for tests."""

    def __init__(self, r: Resources, queue: Queue, *, clock: Callable[[], datetime] = now) -> None:
        self._r = r
        self._queue = queue
        self._clock = clock
        # What a doorbell may say, by the type its topic names (the topic
        # decides the type, not the payload's own `type`), and whose it is.
        # `hello` is two modules', in order: handled below.
        self._handlers: dict[str, Handler] = {
            "event": lambda doorbell, frame, _: events.from_doorbell(r, doorbell, frame),
            "link": lambda doorbell, frame, _: doorbells.link_reading(r, doorbell, frame),
            "wifi-networks": lambda doorbell, frame, _: doorbells.wifi_networks(r, doorbell, frame),
            "wifi-status": lambda doorbell, frame, _: doorbells.wifi_move_status(r, doorbell, frame),
            "update-status": lambda doorbell, frame, said_at: updates.reported(r, doorbell, frame, said_at),
            "faces-status": lambda doorbell, frame, _: doorbells.faces_verdicts(r, doorbell, frame),
            "call-status": lambda doorbell, frame, _: liveview.call_status(r, doorbell.id, frame),
        }

    async def read(self, stopping: asyncio.Event) -> None:
        """Takes messages until `stopping` is set. The long poll in hand when it
        is set runs out (twenty seconds at most: it can't be cut short from
        here), and what it brought is handled and deleted, so nothing waits
        out the visibility timeout because of a deploy."""
        # Named, because the one way this goes wrong unseen is a laptop
        # reading production's queue.
        log.info("Device inbox: reading %s", self._queue.name)
        backoff = 0.0
        paused = False
        while not stopping.is_set():
            if paused:
                await self._until_database_answers(stopping)
                paused = False
                continue
            try:
                messages = await self._queue.receive()
                backoff = 0.0
            except Exception as error:  # SQS itself: unreachable, throttled, credentials gone
                if stopping.is_set():
                    break
                # Nothing has been taken, so nothing to put back: wait and ask again.
                backoff = min(backoff * 2 if backoff else 1.0, RECEIVE_BACKOFF_MAX)
                log.error(
                    "Device inbox: receive failed (%s), again in %ss: %s",
                    type(error).__name__,
                    js_round(backoff),
                    error,
                )
                await _rest(stopping, backoff)
                continue
            if not messages:
                continue

            # At once: the queue has no order to keep, and every handler copes
            # with what arrives out of it.
            outcomes = await asyncio.gather(*(self.handle(message) for message in messages))
            await self._remove(
                [m for m, o in zip(messages, outcomes, strict=True) if o in (Outcome.DONE, Outcome.DROP)]
            )
            # A failure that may pass is almost always the database. Taking
            # more while it is down would spend every message's few deliveries
            # and send them all to the dead-letter queue through no fault of
            # their own, so stop until it answers; the queue keeps them for days.
            if Outcome.RETRY in outcomes:
                paused = True

    async def handle(self, message: Message) -> Outcome:
        """One message to its outcome. Never raises."""
        try:
            envelope, topic, payload, said_at = _envelope(message.body)
        except ValueError as error:
            # Only our own rule writes these, so this is our bug, not a
            # doorbell's. Left alone, it goes to the dead-letter queue after
            # a few deliveries, kept as the evidence a delete would destroy.
            log.error("Device inbox: unreadable envelope, leaving it for the dead-letter queue: %s", error)
            return Outcome.KEEP
        try:
            if found := UP_TOPIC.fullmatch(topic):
                return await self._from_doorbell(found[1], found[2], envelope, payload, said_at)
            if found := PRESENCE_TOPIC.fullmatch(topic):
                return await self._presence(found[1] == "connected", found[2], payload, message)
            return _drop(f"no route for {topic}")
        except Exception as error:  # may pass: kept, and reading pauses
            log.error("Device inbox: %s failed, will try again: %s", topic, error)
            return Outcome.RETRY

    async def _from_doorbell(
        self, slug: str, kind: str, envelope: Mapping[str, object], payload: str, said_at: datetime
    ) -> Outcome:
        if kind != "hello" and kind not in self._handlers:
            return _drop(f'{slug} sent an unknown type "{kind}"')
        # The policy already makes this impossible. Checked anyway: it is the
        # line between "a doorbell said" and "something said it was a doorbell".
        client_id = envelope.get("clientId", MISSING)
        if client_id != slug:
            return _drop(f'{envelope["topic"]} published by client "{js_string(client_id)}"')
        frame = _object(payload)
        if frame is None:
            return _drop(f"{slug}/{kind} is not a JSON object")
        frame["type"] = kind

        age = self._clock() - said_at
        if kind in PERISHABLE and age > PERISHABLE_AGE:
            return _drop(f"{slug}/{kind} is {js_round(age.total_seconds())}s old")

        # One indexed lookup per message, and no cache: the handlers decide
        # things from the doorbell as it is (its faces revision, its update),
        # and they read it fresh in their writes.
        doorbell = await doorbells.with_device_id(self._r.db, slug)
        if doorbell is None:
            return _drop(f'no doorbell "{slug}"')

        if kind == "hello":
            # What it runs, and which list of people it has. Not presence (its
            # connect event says that). An older hello than one already stored
            # says nothing new about faces either.
            if await updates.hello(self._r, doorbell, frame, said_at):
                await doorbells.faces_hello(self._r, doorbell, frame, said_at)
            return Outcome.DONE
        await self._handlers[kind](doorbell, frame, said_at)
        return Outcome.DONE

    async def _presence(self, connected: bool, client_id: str, payload: str, message: Message) -> Outcome:
        event = _object(payload)
        version = event.get("versionNumber") if event else None
        stamp = event.get("timestamp") if event else None
        at = js_date(stamp) if js_finite(stamp) else None
        if event is None or not js_integer(version) or at is None:
            return _drop(f'a presence event for "{client_id}" without a version or time')

        if not connected:
            wait = SETTLE - (self._clock() - at)
            if wait > timedelta(0):
                await self._queue.postpone(message, math.ceil(wait.total_seconds()))
                return Outcome.KEEP

        # The console's test client and anything else that isn't a doorbell
        # connect too; their events are nobody's business here.
        doorbell = await doorbells.with_device_id(self._r.db, client_id)
        if doorbell is None:
            return _drop(f'presence for "{client_id}", which is not a doorbell')

        outcome = await doorbells.apply_presence(
            self._r, doorbell.id, connected=connected, version=int(version), at=at
        )
        if outcome == Presence.DISCONNECTED:
            await liveview.doorbell_gone(self._r, doorbell.id)
        if outcome in (Presence.CONNECTED, Presence.DISCONNECTED):
            reason = event.get("disconnectReason")
            why = f" ({js_string(reason)})" if js_truthy(reason) else ""
            log.info("Presence: %s %s%s", client_id, outcome.value, why)
        return Outcome.DONE

    async def _remove(self, messages: list[Message]) -> None:
        if not messages:
            return
        try:
            for code in await self._queue.delete(messages):
                log.error("Device inbox: could not delete a message (%s); it will be handled again", code)
        except Exception as error:  # they come back, and every handler allows for that
            log.error(
                "Device inbox: delete failed (%s); %d message(s) will be handled again",
                type(error).__name__,
                len(messages),
            )

    async def _until_database_answers(self, stopping: asyncio.Event) -> None:
        """Said every time, both ways. A ping can hang until the database is
        back rather than fail (the driver waits for a server to appear), so
        "only when a ping fails" would leave a whole outage out of the logs."""
        since = time.monotonic()
        log.warning("Device inbox: paused until the database answers")
        delay = 1.0
        while not stopping.is_set():
            try:
                await self._r.db.command("ping")
            except Exception:  # still down: wait longer, up to half a minute
                await _rest(stopping, delay)
                delay = min(delay * 2, PING_BACKOFF_MAX)
                continue
            log.info(
                "Device inbox: the database answers again - reading (paused %ds)",
                js_round(time.monotonic() - since),
            )
            return


def _envelope(body: str) -> tuple[dict[str, Any], str, str, datetime]:
    """The envelope, its topic, the payload as text, and when IoT Core got it.
    Raises ValueError for anything else."""
    envelope = json.loads(body, parse_constant=_not_json)
    if not isinstance(envelope, dict):
        raise ValueError("not an envelope")
    fields = cast(dict[str, Any], envelope)
    topic, payload, received = fields.get("topic"), fields.get("payload"), fields.get("receivedAt")
    said_at = js_date(received) if js_finite(received) else None
    if not isinstance(topic, str) or not isinstance(payload, str) or said_at is None:
        raise ValueError("not an envelope")
    # As Node's Buffer.toString: what isn't UTF-8 becomes U+FFFD.
    return fields, topic, base64.b64decode(payload).decode("utf-8", "replace"), said_at


def _object(text: str) -> dict[str, Any] | None:
    """A JSON object as JSON.parse reads one; None for anything else."""
    try:
        value = json.loads(text, parse_constant=_not_json)
    except ValueError:
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _not_json(constant: str) -> object:
    """NaN and Infinity, which Python's json takes and JSON.parse doesn't."""
    raise ValueError(f"{constant} is not JSON")


def _drop(reason: str) -> Outcome:
    log.warning("Device inbox: dropped - %s", reason)
    return Outcome.DROP


async def _rest(stopping: asyncio.Event, seconds: float) -> None:
    """Sleeps, but wakes for shutdown."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stopping.wait(), timeout=seconds)
