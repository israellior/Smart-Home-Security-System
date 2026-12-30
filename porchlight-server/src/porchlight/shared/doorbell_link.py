"""Telling a doorbell something: Node's devicelink/send.js (toDevice).

Everything the server says to a doorbell is published on
porchlight/<deviceId>/down/<type> through IoT Core's publish API: an HTTPS
call, no connection of the server's own, and IoT Core delivers it to the
doorbell's subscription. QoS 1, so a message published while the doorbell
is away is held for it, unless its expiry passes first: a late message must
do no harm.

Each command has its rule, as in Node: whether it goes to a doorbell that is
offline at all, and how long IoT Core may hold it. A command gets its row
when the module that sends it moves (the task role may publish only those
topics: server.tf).

Sending never fails a request. A message that can't be published is logged,
never with its payload (a Wi-Fi password travels in one), and the caller is
told it didn't go.
"""

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from porchlight.shared.settings import Settings

if TYPE_CHECKING:
    from types_boto3_iot_data import IoTDataPlaneClient

log = logging.getLogger(__name__)

DEFAULT_REGION = "eu-west-1"
"""Node's, where AWS_REGION isn't set."""


@dataclass(frozen=True)
class Rule:
    when_offline: bool
    """Sent to a doorbell that is away (IoT Core holds it), or not at all."""
    expiry: timedelta | None
    """How long IoT Core may hold it; None is as long as the doorbell's session lasts."""


COMMANDS: dict[str, Rule] = {
    # Not to a doorbell that is away: it asks again itself when it's back,
    # on its hello.
    "faces-sync": Rule(when_offline=False, expiry=timedelta(minutes=10)),
    # Only offered to a doorbell that is online (Update now, and the 3 a.m.
    # round), and one offered at 3 a.m. must not arrive at breakfast.
    "update": Rule(when_offline=False, expiry=timedelta(minutes=10)),
    # Not to a doorbell that is away: the person waiting is told it's
    # offline instead, and a scan or a move a minute late is no use.
    "wifi-scan": Rule(when_offline=False, expiry=timedelta(seconds=60)),
    "wifi-join": Rule(when_offline=False, expiry=timedelta(seconds=60)),
    # The answer to an alert (devicelink's inbox reader). Held for a doorbell
    # that is away, for as long as its session lasts: one that never hears
    # it sends the alert again, which is stored as the duplicate it is.
    "event-ack": Rule(when_offline=True, expiry=None),
    # A doorbell deleted: the one permanent refusal. Held for one that is
    # away, for as long as its session lasts, so it learns when it's back
    # and shows the fault pattern instead of calling a server that refuses it.
    "removed": Rule(when_offline=True, expiry=None),
    # Live view (module 9). Asking for the call is held for a doorbell that
    # is away, but briefly: a viewer half a minute later has given up.
    "viewer-requested": Rule(when_offline=True, expiry=timedelta(seconds=30)),
    # Ending it isn't sent to one that is away: its call ended with its
    # connection, and it ends one nobody renews itself, two and a half
    # minutes after the last viewer-requested.
    "call-end": Rule(when_offline=False, expiry=timedelta(seconds=30)),
}


@dataclass(frozen=True)
class Delivery:
    """Whether IoT Core took it (not that the doorbell has read it), and why not."""

    sent: bool
    reason: Literal["offline", "error"] | None = None


OFFLINE = Delivery(sent=False, reason="offline")
SENT = Delivery(sent=True)
FAILED = Delivery(sent=False, reason="error")


class DoorbellLink(Protocol):
    """What the modules ask of the link. An Adapter (GoF) over IoT Core's
    publish API: the modules see this call, not AWS, and the tests record
    what would have been published."""

    async def send(self, device_id: str | None, message: Mapping[str, Any], *, online: bool) -> Delivery:
        """Sends one message to one doorbell. Never raises. `online` is what
        the caller knows: a doorbell's presence as stored, or True when it has
        just heard from it."""
        ...


def rule_for(message: Mapping[str, Any]) -> Rule:
    """The command's rule. A command without one is a programming error, not
    a delivery failure, so it raises."""
    kind = message.get("type")
    rule = COMMANDS.get(kind) if isinstance(kind, str) else None
    if rule is None:
        raise ValueError(f"No delivery rule for {kind!r}")
    return rule


def in_parts(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What goes on the wire. A list of people can be ~170 KB at the limits,
    past MQTT's 128 KB, so faces-sync goes one person per message, each saying
    which part of how many, and the doorbell puts the list back together by
    `part` (IoT Core doesn't promise order). An empty list is still one part:
    it is how everyone is deleted. Anything else goes as it is."""
    if message.get("type") != "faces-sync":
        return [dict(message)]
    revision = message.get("revision")
    people: Sequence[Any] = message.get("people") or []
    if not people:
        return [{"type": "faces-sync", "revision": revision, "part": 1, "parts": 1, "people": []}]
    return [
        {"type": "faces-sync", "revision": revision, "part": i + 1, "parts": len(people), "people": [person]}
        for i, person in enumerate(people)
    ]


def topic(device_id: str, kind: str) -> str:
    return f"porchlight/{device_id}/down/{kind}"


class IotCoreLink:
    """The link through IoT Core's publish API, signed with the task role."""

    def __init__(self, client: IoTDataPlaneClient) -> None:
        self._client = client

    async def send(self, device_id: str | None, message: Mapping[str, Any], *, online: bool) -> Delivery:
        rule = rule_for(message)
        kind = str(message["type"])
        if not device_id:
            return OFFLINE
        if not rule.when_offline and not online:
            return OFFLINE
        try:
            for each in in_parts(message):
                params: dict[str, Any] = {
                    "topic": topic(device_id, kind),
                    "qos": 1,
                    "payload": json.dumps(each, separators=(",", ":")).encode(),
                }
                if rule.expiry is not None:
                    params["messageExpiry"] = int(rule.expiry.total_seconds())
                await asyncio.to_thread(self._client.publish, **params)
        except (BotoCoreError, ClientError) as error:
            # Never the payload.
            log.error("Could not publish %s to %s: %s %s", kind, device_id, type(error).__name__, error)
            return FAILED
        return SENT


class NoLink:
    """Without IoT Core (IOT_DATA_ENDPOINT unset): every doorbell is offline, as in Node."""

    async def send(self, device_id: str | None, message: Mapping[str, Any], *, online: bool) -> Delivery:
        rule_for(message)
        return OFFLINE


def endpoint_host(endpoint: str) -> str:
    """The endpoint as Node takes it: https:// and trailing slashes dropped."""
    return endpoint.removeprefix("https://").rstrip("/")


def iot_core_link(settings: Settings) -> DoorbellLink:
    """The link for these settings; NoLink without an endpoint."""
    if not settings.iot_data_endpoint:
        return NoLink()
    # Stubs are installed for these services alone, so the others' overloads are unknown.
    client: IoTDataPlaneClient = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "iot-data",
        region_name=settings.aws_region or DEFAULT_REGION,
        endpoint_url=f"https://{endpoint_host(settings.iot_data_endpoint)}",
        verify=settings.iot_data_ca_bundle or True,
        config=Config(connect_timeout=5, read_timeout=10, retries={"mode": "standard", "max_attempts": 3}),
    )
    return IotCoreLink(client)
