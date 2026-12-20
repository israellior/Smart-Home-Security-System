"""Playing a doorbell on its link to the server, through the bench's stand-ins.

A real doorbell holds an MQTT connection to IoT Core. What it says, and its
connects and disconnects, reach the server through IoT Core's rules, which
put each one in the inbox (an SQS queue) in an envelope of their own
(infra/terraform/iot.tf):

    {"topic": ..., "receivedAt": <ms>, "clientId": ... (its messages only),
     "payload": <what it published, base64>}

Here the tests write those envelopes into the stand-in queue themselves, and
read what the server published to the doorbell from the fake IoT Core
(harness/fake_iot.py). The doorbell's messages are shaped as its bridge
sends them (`pi/server-bridge.py` in the device repo).
"""

import base64
import json
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

import boto3

from harness import bench
from harness.api import api, expect
from harness.app import Claimed
from harness.doorbells import Doorbell
from harness.fake_iot import FakeIotCore
from harness.people import Person
from harness.waiting import eventually


def _now_ms() -> int:
    return int(time.time() * 1000)


def _encoded(message: dict[str, Any]) -> str:
    return base64.b64encode(json.dumps(message).encode()).decode()


class Link:
    """The inbox the server reads, and the fake it publishes to."""

    def __init__(self, iot_core: FakeIotCore) -> None:
        self.iot_core = iot_core
        address = urlsplit(bench.DEVICE_INBOX_URL)
        self._sqs = boto3.client(
            "sqs",
            endpoint_url=f"{address.scheme}://{address.netloc}",
            region_name="eu-west-1",
            aws_access_key_id="bench",
            aws_secret_access_key="bench",
        )

    def put(self, envelope: dict[str, Any]) -> None:
        """One message into the inbox, as IoT Core's rules would put it."""
        self._sqs.send_message(QueueUrl=bench.DEVICE_INBOX_URL, MessageBody=json.dumps(envelope))

    def doorbell(self, hardware: Doorbell) -> OnTheLink:
        return OnTheLink(self, hardware)


class OnTheLink:
    """One doorbell on its link: connecting, saying things, and what it was sent."""

    def __init__(self, link: Link, hardware: Doorbell) -> None:
        self._link = link
        self.hardware = hardware
        self._connection = 0

    @property
    def device_id(self) -> str:
        return self.hardware.device_id

    def connect(self) -> None:
        """IoT Core's connect event. Each connection has a higher version."""
        self._connection += 1
        self._presence("connected")

    def disconnect(self, *, connection: int | None = None, at: int | None = None) -> None:
        """IoT Core's disconnect event: for the current connection unless told
        which, and now unless told when (in ms)."""
        self._presence("disconnected", at=at, connection=connection)

    def hello(self, **capabilities: Any) -> None:
        """What the bridge says first on every connection: what it runs and can do.
        By default a current doorbell that updates itself and changes networks."""
        frame = {"version": "ct-1.0", "updater": True, "wifi": True, "kvsCall": False, "setupSsid": None}
        self.say("hello", **(frame | capabilities))

    def say(
        self, kind: str, /, *, received_at: int | None = None, published_by: str | None = None, **frame: Any
    ) -> None:
        """A message published on porchlight/<id>/up/<kind>: by this doorbell,
        unless `published_by` names another client; now, unless `received_at`
        (ms) says when IoT Core took it."""
        self._link.put(
            {
                "topic": f"porchlight/{self.device_id}/up/{kind}",
                "receivedAt": received_at or _now_ms(),
                "clientId": published_by or self.device_id,
                "payload": _encoded({"type": kind, **frame}),
            }
        )

    def sent(self, kind: str, within: float = 5.0) -> dict[str, Any]:
        """The next message the server published to this doorbell on .../down/<kind>."""
        return self._link.iot_core.take(self._down(kind), within)

    def all_sent(self, kind: str, within: float = 1.0) -> list[dict[str, Any]]:
        """Everything on .../down/<kind> after waiting this long, for checking what wasn't sent."""
        return self._link.iot_core.waiting(self._down(kind), within)

    def _down(self, kind: str) -> str:
        return f"porchlight/{self.device_id}/down/{kind}"

    @property
    def connection(self) -> int:
        """The current connection's version, which rises with every connect."""
        return self._connection

    def _presence(self, event: str, *, at: int | None = None, connection: int | None = None) -> None:
        when = at or _now_ms()
        payload = {
            "clientId": self.device_id,
            "timestamp": when,
            "eventType": event,
            "sessionIdentifier": str(uuid.uuid4()),
            "principalIdentifier": "bench-certificate",
            "versionNumber": self._connection if connection is None else connection,
        }
        if event == "disconnected":
            payload |= {"clientInitiatedDisconnect": False, "disconnectReason": "CONNECTION_LOST"}
        self._link.put(
            {
                "topic": f"$aws/events/presence/{event}/{self.device_id}",
                "receivedAt": when,
                "payload": _encoded(payload),
            }
        )


def the_doorbell(person: Person, doorbell_id: str) -> dict[str, Any]:
    """The doorbell as the app sees it."""
    return expect(api(person).get(f"/api/devices/{doorbell_id}"), 200)["device"]


def bring_online(link: Link, doorbell: Claimed, person: Person, **capabilities: Any) -> OnTheLink:
    """The doorbell connects and says hello, and the server has taken both in."""
    bell = link.doorbell(doorbell.hardware)
    bell.connect()
    bell.hello(**capabilities)
    expected = capabilities.get("version", "ct-1.0")
    eventually(
        lambda: the_doorbell(person, doorbell.id),
        lambda shown: shown["status"] == "online" and (shown["firmware"] or {}).get("version") == expected,
    )
    return bell
