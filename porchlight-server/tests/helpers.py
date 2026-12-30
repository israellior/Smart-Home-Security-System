"""What the tests share that isn't a fixture: the fake network, key pairs,
a switchable caller, live news heard in memory, buckets in memory, a link to
the doorbells that records, doorbells put straight into the database, and
the api built for a test."""

import base64
import hashlib
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx2
from bson import ObjectId
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo.database import Database

from porchlight.accounts import Caller, current_user
from porchlight.api import create_app
from porchlight.events._bucket import GRANT, PLAYBACK, Grant, Link, clip_key, pending_key
from porchlight.liveview._video import Grant as ViewerGrant
from porchlight.shared.doorbell_link import OFFLINE, SENT, Delivery, in_parts, rule_for
from porchlight.shared.redis import News, Order, order_message
from porchlight.shared.resources import Resources
from porchlight.shared.settings import Settings

APP_ORIGIN = "https://app.example"

type Handler = Callable[[httpx2.Request], httpx2.Response]


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


@dataclass(frozen=True)
class KeyPair:
    """A P-256 key pair as web-push and browsers write them."""

    private: ec.EllipticCurvePrivateKey

    @property
    def public_b64(self) -> str:
        return b64url(public_bytes(self.private))

    @property
    def private_b64(self) -> str:
        return b64url(self.private.private_numbers().private_value.to_bytes(32, "big"))


def new_key_pair() -> KeyPair:
    return KeyPair(ec.generate_private_key(ec.SECP256R1()))


@dataclass
class FakeNetwork:
    """Stands in for every server the api calls, by host. A host nobody
    answers for is a connection error, as an unreachable one would be."""

    hosts: dict[str, Handler] = field(default_factory=dict[str, Handler])
    requests: list[httpx2.Request] = field(default_factory=list[httpx2.Request])

    def answer(self, host: str, handler: Handler) -> None:
        self.hosts[host] = handler

    def to(self, host: str) -> list[httpx2.Request]:
        return [request for request in self.requests if request.url.host == host]

    def transport(self) -> httpx2.MockTransport:
        def handle(request: httpx2.Request) -> httpx2.Response:
            self.requests.append(request)
            handler = self.hosts.get(request.url.host)
            if handler is None:
                raise httpx2.ConnectError(f"nothing answers at {request.url.host}", request=request)
            return handler(request)

        return httpx2.MockTransport(handle)


@dataclass
class SignedInAs:
    """Who the api thinks is calling. Tests switch it to play two people."""

    caller: Caller = field(default_factory=lambda: new_caller())


def new_caller() -> Caller:
    return Caller(user_id=ObjectId(), auth_time=datetime.now(UTC))


def settings(mongodb_uri: str, **values: Any) -> Settings:
    return Settings(mongodb_uri=SecretStr(mongodb_uri), client_origin=APP_ORIGIN, **values)


def running(
    app_settings: Settings,
    network: FakeNetwork,
    signed_in: SignedInAs | None,
    *,
    news: News | None = None,
    orders: HeardOrders | None = None,
    link: RecordingLink | None = None,
) -> TestClient:
    """The api, with calls out going to `network`, and the sign-in check
    replaced by `signed_in` (None keeps the real check). `news` and `orders`
    hear what would go to Redis, and `link` what would go to a doorbell."""
    app = create_app(app_settings, http_transport=network.transport(), news=news, orders=orders, link=link)
    if signed_in is not None:
        app.dependency_overrides[current_user] = lambda: signed_in.caller
    return TestClient(app)


@dataclass
class HeardNews:
    """Live news, heard in memory instead of published to Redis."""

    told: list[tuple[ObjectId, dict[str, Any]]] = field(default_factory=list[tuple[ObjectId, dict[str, Any]]])

    async def tell(self, doorbell: ObjectId, frame: Mapping[str, object]) -> None:
        self.told.append((doorbell, dict(frame)))

    def frames(self, kind: str | None = None) -> list[dict[str, Any]]:
        return [frame for _, frame in self.told if kind is None or frame.get("type") == kind]


@dataclass
class HeardOrders:
    """Orders for Node, heard in memory instead of published to Redis."""

    given: list[Order] = field(default_factory=list[Order])

    async def give(self, order: Order) -> None:
        self.given.append(order)

    def messages(self) -> list[dict[str, object]]:
        """As they would go on the channel."""
        return [order_message(order) for order in self.given]


@dataclass
class MemoryBucket:
    """The clips' bucket in memory: object key → its size."""

    objects: dict[str, int] = field(default_factory=dict[str, int])
    failing_deletes: bool = False

    def upload(self, device_id: str, event_id: str, size: int) -> None:
        """What the doorbell's PUT to its grant does."""
        self.objects[pending_key(device_id, event_id)] = size

    async def upload_grant(self, device_id: str, event_id: str, size: int | None, *, at: datetime) -> Grant:
        return Grant(url=f"https://bucket.example/{pending_key(device_id, event_id)}", expires_at=at + GRANT)

    async def playback(self, device_id: str, event_id: str, *, at: datetime) -> Link:
        return Link(url=f"https://bucket.example/{clip_key(device_id, event_id)}", expires_at=at + PLAYBACK)

    async def uploaded_size(self, device_id: str, event_id: str) -> int | None:
        return self.objects.get(pending_key(device_id, event_id))

    async def stored_size(self, device_id: str, event_id: str) -> int | None:
        return self.objects.get(clip_key(device_id, event_id))

    async def promote(self, device_id: str, event_id: str) -> None:
        self.objects[clip_key(device_id, event_id)] = self.objects.pop(pending_key(device_id, event_id))

    async def delete(self, device_id: str, event_ids: list[str]) -> int:
        if self.failing_deletes:
            return len(event_ids)
        for event_id in event_ids:
            self.objects.pop(clip_key(device_id, event_id), None)
            self.objects.pop(pending_key(device_id, event_id), None)
        return 0


@dataclass
class MemoryPhotoBucket:
    """The faces' photos in memory: object key → its bytes. A link names the key."""

    objects: dict[str, bytes] = field(default_factory=dict[str, bytes])
    failing_deletes: bool = False
    on_put: Callable[[], None] | None = None
    """Runs as a photo is stored: something else happening meanwhile."""

    async def put(self, key: str, photo: bytes) -> None:
        self.objects[key] = photo
        if self.on_put is not None:
            self.on_put()

    async def delete(self, keys: list[str]) -> int:
        if self.failing_deletes:
            return len(keys)
        for key in keys:
            self.objects.pop(key, None)
        return 0

    async def link(self, key: str) -> str:
        return f"https://photos.example/{key}?for=2h"


@dataclass
class RecordingLink:
    """The link to the doorbells, recording what IoT Core would have been
    given, part by part, by topic; with Node's rules (offline, unknown command)."""

    published: list[tuple[str, dict[str, Any]]] = field(default_factory=list[tuple[str, dict[str, Any]]])

    async def send(self, device_id: str | None, message: Mapping[str, Any], *, online: bool) -> Delivery:
        rule = rule_for(message)
        if not device_id or (not rule.when_offline and not online):
            return OFFLINE
        for part in in_parts(message):
            self.published.append((f"porchlight/{device_id}/down/{message['type']}", part))
        return SENT

    def to(self, device_id: str) -> list[dict[str, Any]]:
        """What this doorbell was sent, in order."""
        return [message for topic, message in self.published if topic.split("/")[1] == device_id]


@dataclass(frozen=True)
class Porch:
    """A doorbell put straight into the database, as Node's models write it,
    with hardware behind it and its credential."""

    id: ObjectId
    device_id: str
    secret: str

    @property
    def credential(self) -> dict[str, str]:
        """The doorbell's Authorization header."""
        return {"Authorization": f"Bearer pl_{self.device_id}_{self.secret}"}

    @property
    def events(self) -> str:
        return f"/api/devices/{self.id}/events"

    @property
    def faces(self) -> str:
        return f"/api/devices/{self.id}/faces"


def a_porch(db: Database[dict[str, Any]], *, name: str = "Front door", **fields: Any) -> Porch:
    """A doorbell with hardware and nobody on it yet."""
    device_id = f"porch-{secrets.token_hex(4)}"
    secret = b64url(secrets.token_bytes(32))
    at = datetime.now(UTC)
    doorbell = db["devices"].insert_one(
        {
            "name": name,
            "deviceId": device_id,
            "credentialHash": hashlib.sha256(secret.encode()).hexdigest(),
            "createdAt": at,
            "updatedAt": at,
            "__v": 0,
            **fields,
        }
    )
    return Porch(id=doorbell.inserted_id, device_id=device_id, secret=secret)


def a_person(
    db: Database[dict[str, Any]],
    porch: Porch,
    *,
    user_id: ObjectId | None = None,
    name: str = "Lior",
    role: str = "owner",
    ring: bool = True,
    motion: bool = True,
) -> ObjectId:
    """Someone on the doorbell, with these alerts on. Their id."""
    user_id = user_id or ObjectId()
    # Everyone has an email, and only one person has each (users' email_1).
    person = {"name": name, "email": f"{user_id}@example.com"}
    db["users"].update_one({"_id": user_id}, {"$setOnInsert": person}, upsert=True)
    db["memberships"].insert_one(
        {"device": porch.id, "user": user_id, "role": role, "notifRing": ring, "notifMotion": motion}
    )
    return user_id


def days_ago(days: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


def resources_of(client: TestClient) -> Resources:
    """What the running api shares, for calling a module's code directly."""
    return cast(Resources, cast(FastAPI, client.app).state.resources)


def settle(client: TestClient) -> None:
    """Waits for the work the api started after answering (an alert's pushes)."""
    portal = client.portal
    assert portal is not None, "the api isn't running: use it in a with block"
    portal.call(resources_of(client).background.idle)


VIDEO_ACCOUNT = "123456789012"
"""AWS's own example account, for the ARNs the KVS stand-in answers with."""

VIDEO = {"video_credentials_endpoint": "credentials.iot.example", "video_role_alias": "porchlight-test-video"}
"""Settings with live video through KVS set up."""


def channel_of(device_id: str) -> str:
    return f"arn:aws:kinesisvideo:eu-west-1:{VIDEO_ACCOUNT}:channel/porchlight-{device_id}/1700000000000"


@dataclass
class StandInVideo:
    """KVS, as far as live view reaches it, recorded."""

    ensured: list[str] = field(default_factory=list[str])
    granted: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    joined: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    failing_ensure: Exception | None = None
    failing_grant: Exception | None = None
    failing_join: Exception | None = None

    async def ensure(self, device_id: str) -> dict[str, str]:
        if self.failing_ensure is not None:
            raise self.failing_ensure
        self.ensured.append(device_id)
        return {
            "channelArn": channel_of(device_id),
            "streamArn": f"arn:aws:kinesisvideo:eu-west-1:{VIDEO_ACCOUNT}:stream/porchlight-{device_id}/1",
        }

    async def delete(self, device_id: str) -> None:
        return None

    async def grant(self, channel_arn: str, client_id: str) -> ViewerGrant:
        if self.failing_grant is not None:
            raise self.failing_grant
        self.granted.append((channel_arn, client_id))
        return ViewerGrant(
            url=f"wss://v-1.kinesisvideo.eu-west-1.amazonaws.com/?X-Amz-ClientId={client_id}",
            ice_servers=[
                {"urls": "stun:stun.kinesisvideo.eu-west-1.amazonaws.com:443"},
                {"urls": ["turn:1.2.3.4:443?transport=udp"], "username": "u", "credential": "c"},
            ],
            expires_at=datetime(2026, 12, 29, 12, 2, tzinfo=UTC),
        )

    async def join(self, channel_arn: str, client_id: str) -> None:
        if self.failing_join is not None:
            raise self.failing_join
        self.joined.append((channel_arn, client_id))
