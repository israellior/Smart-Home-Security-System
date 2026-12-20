"""What the tests share that isn't a fixture: the fake network, key pairs,
a switchable caller, and the api built for a test."""

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx2
from bson import ObjectId
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from pydantic import SecretStr

from porchlight.accounts import Caller, current_user
from porchlight.api import create_app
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


def running(app_settings: Settings, network: FakeNetwork, signed_in: SignedInAs | None) -> TestClient:
    """The api, with calls out going to `network`, and the sign-in check
    replaced by `signed_in` (None keeps the real check)."""
    app = create_app(app_settings, http_transport=network.transport())
    if signed_in is not None:
        app.dependency_overrides[current_user] = lambda: signed_in.caller
    return TestClient(app)
