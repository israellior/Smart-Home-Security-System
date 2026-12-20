"""/api/push: the app gets the public key, saves and deletes its browser's
subscription, and asks for a test notification to that browser only.

Node's answers, word for word (controllers/pushController.js), with two
differences. Keys must be the sizes a browser's are (quirk 9: Node saved
any text). And a test without push keys is a 503, as the key already is,
where Node answered 502.
"""

import math
import time
from datetime import timedelta
from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from porchlight.accounts import SignedIn
from porchlight.notifications._subscriptions import Subscriptions
from porchlight.notifications._webpush import WebPush, b64url_decode, is_push_service
from porchlight.shared.limits import RateLimits
from porchlight.shared.resources import Resources, resources

NOT_SET_UP = "Notifications are not set up on this server"
NOT_A_SUBSCRIPTION = "That is not a push subscription this server can use"
ENDPOINT_REQUIRED = "endpoint is required"
TOO_MANY_TESTS = "Too many tests. Try again in a few minutes."
NOT_ON = "Notifications are not on for this device"
GONE = "This device stopped accepting notifications. Turn them on again."
REFUSED = "The notification service didn't accept it. Try again in a moment."

TESTS_ALLOWED = 5
TESTS_WINDOW = timedelta(minutes=10)

router = APIRouter(prefix="/api/push")

JsonBody = Annotated[Any, Body()]


def web_push(r: Resources) -> WebPush | None:
    """The push sender, made once per app; None without push keys."""
    settings = r.settings
    if settings.vapid_public_key is None or settings.vapid_private_key is None:
        return None
    return WebPush(
        public_key=settings.vapid_public_key,
        private_key=settings.vapid_private_key.get_secret_value(),
        # Who the push services may contact. Apple refuses anything but an
        # https: URL or a mailto:, so a localhost origin reaches Chrome and
        # Firefox but not an iPhone.
        subject=settings.vapid_subject or settings.client_origin,
        http=r.http,
    )


class _Keys(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)

    @field_validator("p256dh")
    @classmethod
    def _a_browsers_public_key(cls, value: str) -> str:
        return _of_size(value, 65)

    @field_validator("auth")
    @classmethod
    def _a_browsers_secret(cls, value: str) -> str:
        return _of_size(value, 16)


class _NewSubscription(BaseModel):
    """What the browser's PushSubscription.toJSON() gives. expirationTime and
    anything else are ignored, as Node ignores them."""

    model_config = ConfigDict(extra="ignore")

    endpoint: str = Field(max_length=1000)
    keys: _Keys

    @field_validator("endpoint")
    @classmethod
    def _a_push_service(cls, value: str) -> str:
        if not is_push_service(value):
            raise ValueError("not a push service")
        return value


def _of_size(value: str, size: int) -> str:
    """The key decodes from base64url to exactly `size` bytes."""
    try:
        decoded = b64url_decode(value)
    except ValueError:
        raise ValueError("not base64url") from None
    if len(decoded) != size:
        raise ValueError(f"not {size} bytes")
    return value


def _endpoint(body: Any) -> str:
    endpoint = cast(dict[str, object], body).get("endpoint") if isinstance(body, dict) else None
    if not isinstance(endpoint, str):
        raise HTTPException(status_code=400, detail=ENDPOINT_REQUIRED)
    return endpoint


@router.get("/key")
async def public_key(r: Annotated[Resources, Depends(resources)]) -> dict[str, str]:
    """Open to anyone: the key is public, and the app needs it before signing in."""
    push = r.per_app(web_push)
    if push is None:
        raise HTTPException(status_code=503, detail=NOT_SET_UP)
    return {"publicKey": push.public_key}


@router.put("/subscriptions", status_code=204)
async def save_subscription(
    caller: SignedIn,
    r: Annotated[Resources, Depends(resources)],
    body: JsonBody = None,
    user_agent: Annotated[str, Header()] = "",
) -> None:
    try:
        new = _NewSubscription.model_validate(body)
    except ValidationError:
        raise HTTPException(status_code=400, detail=NOT_A_SUBSCRIPTION) from None
    await Subscriptions(r.db).save(
        user=caller.user_id,
        endpoint=new.endpoint,
        p256dh=new.keys.p256dh,
        auth=new.keys.auth,
        user_agent=user_agent[:300],
    )


@router.delete("/subscriptions", status_code=204)
async def delete_subscription(
    caller: SignedIn, r: Annotated[Resources, Depends(resources)], body: JsonBody = None
) -> None:
    await Subscriptions(r.db).delete(user=caller.user_id, endpoint=_endpoint(body))


@router.post("/test", status_code=204)
async def send_test(
    caller: SignedIn, r: Annotated[Resources, Depends(resources)], body: JsonBody = None
) -> None:
    endpoint = _endpoint(body)

    # Each test is a call to someone else's push service, so it's counted
    # even when there turns out to be nothing to send to.
    verdict = await RateLimits(r.db).consume(
        "push-test", str(caller.user_id), limit=TESTS_ALLOWED, window=TESTS_WINDOW
    )
    if not verdict.allowed:
        retry_after = max(1, math.ceil(verdict.retry_after.total_seconds()))
        raise HTTPException(status_code=429, detail=TOO_MANY_TESTS, headers={"Retry-After": str(retry_after)})

    subscriptions = Subscriptions(r.db)
    subscription = await subscriptions.find(user=caller.user_id, endpoint=endpoint)
    if subscription is None:
        raise HTTPException(status_code=404, detail=NOT_ON)
    push = r.per_app(web_push)
    if push is None:
        raise HTTPException(status_code=503, detail=NOT_SET_UP)

    outcome = await push.send(
        endpoint=subscription.endpoint,
        p256dh=subscription.p256dh,
        auth=subscription.auth,
        message={
            "title": "Notifications are on",
            "body": "This is how you'll know someone is at your door.",
            "url": "/",
            "tag": "test",
            "timestamp": int(time.time() * 1000),
        },
        urgency="high",
    )
    await subscriptions.record(
        delivered=[subscription.id] if outcome.ok else [], gone=[subscription.id] if outcome.gone else []
    )
    if outcome.gone:
        raise HTTPException(status_code=410, detail=GONE)
    if not outcome.ok:
        raise HTTPException(status_code=502, detail=REFUSED)
