"""The faces' photos in the bucket: Node's config/storage.js, the faces part.

    faces/<deviceId>/<personId>/<photoId>.jpg

One cropped face each, JPEG, a few tens of kilobytes. Unlike clips, this
server carries these bytes once, on the way in: they are small, they come
from a member's browser, and checking them here is simpler than signing an
upload for each. They go out as signed links: to the doorbell, which codes
them and keeps no picture, and to the app, to show who is saved. No
lifecycle rule: a photo lives as long as its person.

The links last two hours (the doorbell may be busy recording when the list
arrives; the brief promises it at least an hour), so they are signed with
the storage user's key, not the task role, whose credentials are temporary
and take a link with them when they go (shared/storage.py). Writing and
deleting use the task role.
"""

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Protocol

from porchlight.shared.settings import Settings
from porchlight.shared.storage import s3_client, signs_with_key

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

log = logging.getLogger(__name__)

FACE_TYPE = "image/jpeg"

LINK = timedelta(hours=2)

DELETES_AT_ONCE = 16


def face_key(device_id: str, person_id: str, photo_id: str) -> str:
    """The ids are checked before they get here (_faces.py: is_id)."""
    return f"faces/{device_id}/{person_id}/{photo_id}.jpg"


class PhotoBucket(Protocol):
    """What the faces ask of the bucket. An Adapter (GoF): the routes see
    these calls, not S3, and the tests put an in-memory bucket in its place."""

    async def put(self, key: str, photo: bytes) -> None: ...

    async def delete(self, keys: list[str]) -> int:
        """Deletes these photos. How many deletes failed."""
        ...

    async def link(self, key: str) -> str:
        """A link to read one photo, good for two hours."""
        ...


class S3PhotoBucket:
    def __init__(self, *, bucket: str, client: S3Client, signer: S3Client) -> None:
        self._bucket = bucket
        self._client = client
        self._signer = signer

    async def put(self, key: str, photo: bytes) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=photo,
            ContentType=FACE_TYPE,
            ContentLength=len(photo),
        )

    async def delete(self, keys: list[str]) -> int:
        # One DeleteObject per key, as for clips: the batch call needs a
        # checksum header. Deleting a key that isn't there succeeds.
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

    async def link(self, key: str) -> str:
        return await asyncio.to_thread(
            self._signer.generate_presigned_url,
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=int(LINK.total_seconds()),
        )


def s3_photo_bucket(settings: Settings) -> S3PhotoBucket | None:
    """The photos in the configured bucket; None without one."""
    client = s3_client(settings)
    signer = s3_client(settings, lasting=True)
    if client is None or signer is None or settings.storage_bucket is None:
        return None
    if not signs_with_key(settings, lasting=True):
        log.warning(
            "Faces' photo links are signed with the task role and may stop working before their"
            " two hours: set STORAGE_ACCESS_KEY_ID and STORAGE_SECRET_ACCESS_KEY"
        )
    return S3PhotoBucket(bucket=settings.storage_bucket, client=client, signer=signer)
