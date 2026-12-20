"""Sends one message to one browser, through its vendor's push service.

A Facade (GoF): `send` is the whole interface. Behind it are the endpoint
check, the message encrypted for that one browser (RFC 8291, aes128gcm), the
request signed with the server's VAPID key (RFC 8292), and the POST with its
TTL and urgency. Node's web-push library does the same work
(services/notifications/channels/webPush.js).
"""

import base64
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import http_ece
import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

PUSH_SERVICE_HOSTS = (
    "fcm.googleapis.com",  # Chrome, Edge on Android, Samsung Internet, Opera
    "push.services.mozilla.com",  # Firefox
    "push.apple.com",  # Safari, and Home Screen apps on iPhone and iPad
    "notify.windows.com",  # Edge on Windows
)
"""The push services a subscription may point at, by host. The endpoint
comes from whoever holds a token, so this is what stops it being a way to
make the server send requests anywhere (into the VPC, or at the instance's
metadata). Node's list."""

TTL_SECONDS = 5 * 60
"""How long a push service holds a message for a phone that's off. A ring
from five minutes ago is still worth knowing about; one from an hour ago
would only confuse."""

VAPID_LIFETIME_SECONDS = 12 * 60 * 60
"""How long a signature is good for, as web-push signs (the services allow up to 24 hours)."""


def b64url_decode(text: str) -> bytes:
    """base64url, with or without its padding, as browsers and web-push write keys."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_push_service(endpoint: str) -> bool:
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError:
        return False
    host = url.hostname or ""
    if url.scheme != "https" or port is not None:
        return False
    return any(host == known or host.endswith(f".{known}") for known in PUSH_SERVICE_HOSTS)


@dataclass(frozen=True)
class Outcome:
    ok: bool
    gone: bool
    """The push service says this subscription will never work again (404 or 410)."""
    reason: str


class WebPush:
    def __init__(self, *, public_key: str, private_key: str, subject: str, http: httpx2.AsyncClient) -> None:
        number = int.from_bytes(b64url_decode(private_key), "big")
        self._signing_key = ec.derive_private_key(number, ec.SECP256R1())
        derived = self._signing_key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        if derived != b64url_decode(public_key):
            raise ValueError("VAPID_PUBLIC_KEY is not the public half of VAPID_PRIVATE_KEY")
        self.public_key = public_key
        self._subject = subject
        self._http = http

    async def send(
        self,
        *,
        endpoint: str,
        p256dh: str,
        auth: str,
        message: Mapping[str, object],
        urgency: Literal["high", "normal"] = "normal",
    ) -> Outcome:
        """Sends `message` as JSON. Never raises: the outcome says what happened."""
        if not is_push_service(endpoint):
            return Outcome(ok=False, gone=True, reason="not a push service")
        try:
            body = encrypt(json.dumps(message).encode(), p256dh=p256dh, auth=auth)
        except (ValueError, http_ece.ECEException) as error:
            # A key that was never a browser's (Node saved any text: quirk 9) can
            # never work, so it is as gone as a revoked one.
            return Outcome(ok=False, gone=True, reason=f"unusable keys: {error}"[:200])
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "aes128gcm",
            "TTL": str(TTL_SECONDS),
            "Urgency": urgency,
            "Authorization": self._vapid(endpoint),
        }
        try:
            answer = await self._http.post(endpoint, content=body, headers=headers)
        except httpx2.HTTPError as error:
            return Outcome(ok=False, gone=False, reason=f"network: {error}"[:200])
        if answer.is_success:
            return Outcome(ok=True, gone=False, reason="")
        gone = answer.status_code in (404, 410)
        return Outcome(ok=False, gone=gone, reason=f"{answer.status_code}: {answer.text[:200]}")

    def _vapid(self, endpoint: str) -> str:
        """The signature a push service asks for: who we are, for this service, until when."""
        url = urlsplit(endpoint)
        claims = {
            "aud": f"{url.scheme}://{url.netloc}",
            "exp": int(time.time()) + VAPID_LIFETIME_SECONDS,
            "sub": self._subject,
        }
        token = jwt.encode(claims, self._signing_key, algorithm="ES256")
        return f"vapid t={token}, k={self.public_key}"


def encrypt(plaintext: bytes, *, p256dh: str, auth: str) -> bytes:
    """The message as only that browser can read it: a fresh key pair per
    message, agreed with the browser's key (p256dh) and its secret (auth)."""
    return http_ece.encrypt(
        plaintext,
        salt=os.urandom(16),
        private_key=ec.generate_private_key(ec.SECP256R1()),
        dh=b64url_decode(p256dh),
        auth_secret=b64url_decode(auth),
        version="aes128gcm",
    )
