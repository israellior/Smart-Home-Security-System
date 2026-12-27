"""The clips in the bucket: Node's config/storage.js, the clip part.

The server never carries a byte of video. It hands the doorbell a grant to
PUT one object, and a member a link to GET one, both for 15 minutes, and
the bytes go straight between them and S3.

    pending/<deviceId>/<eventId>.mp4   uploaded, not yet confirmed; the
                                       bucket's lifecycle rule clears these
    clips/<deviceId>/<eventId>.mp4     confirmed and playable

Signed with the task role's credentials, which the SDK renews 15 minutes
before they end, so a link outlives its 15 minutes.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from botocore.exceptions import BotoCoreError, ClientError

from porchlight.shared.settings import Settings
from porchlight.shared.storage import js_component, object_size, s3_client

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

log = logging.getLogger(__name__)

CLIP_TYPE = "video/mp4"

GRANT = timedelta(minutes=15)
"""Long enough that a doorbell retries a failed confirm a dozen times before
it has to upload the clip again."""

PLAYBACK = timedelta(minutes=15)
"""Long enough to start a clip and seek around in it."""

DELETES_AT_ONCE = 16


@dataclass(frozen=True)
class Grant:
    """Where and how to upload one clip: a PUT with exactly these headers."""

    url: str
    expires_at: datetime
    method: str = "PUT"
    headers: dict[str, str] = field(default_factory=lambda: {"Content-Type": CLIP_TYPE})


@dataclass(frozen=True)
class Link:
    url: str
    expires_at: datetime


class ClipBucket(Protocol):
    """What Events asks of the bucket. An Adapter (GoF): the routes see these
    calls, not S3, and the tests put an in-memory bucket in its place."""

    async def upload_grant(self, device_id: str, event_id: str, size: int | None, *, at: datetime) -> Grant:
        """A grant to upload exactly `size` bytes, or (without a size) any."""
        ...

    async def playback(self, device_id: str, event_id: str, *, at: datetime) -> Link: ...

    async def uploaded_size(self, device_id: str, event_id: str) -> int | None:
        """A pending upload's size, or None if there's none."""
        ...

    async def stored_size(self, device_id: str, event_id: str) -> int | None:
        """A confirmed clip's size, or None if there's none."""
        ...

    async def promote(self, device_id: str, event_id: str) -> None:
        """Moves a confirmed upload out of pending/."""
        ...

    async def delete(self, device_id: str, event_ids: list[str]) -> int:
        """Deletes every object these events have. How many deletes failed."""
        ...


def pending_key(device_id: str, event_id: str) -> str:
    return f"pending/{device_id}/{js_component(event_id)}.mp4"


def clip_key(device_id: str, event_id: str) -> str:
    return f"clips/{device_id}/{js_component(event_id)}.mp4"


class S3ClipBucket:
    """Clips in Amazon S3, or in a stand-in such as the bench's S3Mock."""

    def __init__(self, *, bucket: str, client: S3Client) -> None:
        self._bucket = bucket
        self._client = client

    async def upload_grant(self, device_id: str, event_id: str, size: int | None, *, at: datetime) -> Grant:
        # With a size, Content-Length and Content-Type are signed: S3 refuses
        # any other length on the signature alone. Without one (doorbells from
        # before they sent it) only the host is signed, as Node signs it, so
        # those uploaders are held to nothing new. Never a checksum header:
        # the doorbell's urllib sends none.
        params: dict[str, object] = {"Bucket": self._bucket, "Key": pending_key(device_id, event_id)}
        if size is not None:
            params |= {"ContentType": CLIP_TYPE, "ContentLength": size}
        url = await asyncio.to_thread(
            self._client.generate_presigned_url,
            "put_object",
            Params=params,
            ExpiresIn=int(GRANT.total_seconds()),
        )
        return Grant(url=url, expires_at=at + GRANT)

    async def playback(self, device_id: str, event_id: str, *, at: datetime) -> Link:
        url = await asyncio.to_thread(
            self._client.generate_presigned_url,
            "get_object",
            Params={"Bucket": self._bucket, "Key": clip_key(device_id, event_id)},
            ExpiresIn=int(PLAYBACK.total_seconds()),
        )
        return Link(url=url, expires_at=at + PLAYBACK)

    async def uploaded_size(self, device_id: str, event_id: str) -> int | None:
        return await object_size(self._client, bucket=self._bucket, key=pending_key(device_id, event_id))

    async def stored_size(self, device_id: str, event_id: str) -> int | None:
        return await object_size(self._client, bucket=self._bucket, key=clip_key(device_id, event_id))

    async def promote(self, device_id: str, event_id: str) -> None:
        # Copy, then delete. A failed delete leaves a copy in pending/ for the
        # lifecycle rule; deleting first and failing the copy would lose the clip.
        source = pending_key(device_id, event_id)
        await asyncio.to_thread(
            self._client.copy_object,
            Bucket=self._bucket,
            Key=clip_key(device_id, event_id),
            CopySource={"Bucket": self._bucket, "Key": source},
            ContentType=CLIP_TYPE,
            MetadataDirective="REPLACE",
        )
        try:
            await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=source)
        except (BotoCoreError, ClientError) as error:
            log.warning("Could not remove pending clip %s: %s", source, error)

    async def delete(self, device_id: str, event_ids: list[str]) -> int:
        # One DeleteObject per key, as Node does, rather than a batch: the
        # batch call needs a checksum header. Deleting a key that isn't there
        # succeeds, so asking for both places is free.
        keys = [
            key
            for event_id in event_ids
            for key in (clip_key(device_id, event_id), pending_key(device_id, event_id))
        ]
        failed = 0
        for start in range(0, len(keys), DELETES_AT_ONCE):
            results = await asyncio.gather(
                *(
                    asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
                    for key in keys[start : start + DELETES_AT_ONCE]
                ),
                return_exceptions=True,
            )
            failed += sum(1 for result in results if isinstance(result, BaseException))
        return failed


def s3_clip_bucket(settings: Settings) -> S3ClipBucket | None:
    """The clips in the configured bucket; None without one."""
    client = s3_client(settings)
    if client is None or settings.storage_bucket is None:
        return None
    return S3ClipBucket(bucket=settings.storage_bucket, client=client)
