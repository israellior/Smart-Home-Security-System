"""The signed bundles in the bucket, under releases/<version>.raucb: one
object per version, uploaded by the build machine's publish script and
downloaded by every doorbell that updates to it. Node's
config/storage.js, the release part.

The server never holds the signing key and never reads a bundle: it hands
the script a grant for exactly one file, and checks the file's size before
publishing. A bundle the build machine didn't sign is refused by RAUC on
the doorbell, whatever is in the bucket.
"""

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from porchlight.shared.settings import Settings
from porchlight.shared.storage import js_component, object_size, s3_client

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

BUNDLE_TYPE = "application/octet-stream"

GRANT_SECONDS = 15 * 60
"""How long the script has to start the upload, as in Node. Signed with the
task role's credentials, which the SDK renews 15 minutes before they end,
so a grant always outlives its 15 minutes."""


@dataclass(frozen=True)
class Grant:
    """Where and how to upload one bundle: a PUT with exactly these headers."""

    url: str
    method: str = "PUT"
    headers: dict[str, str] = field(default_factory=lambda: {"Content-Type": BUNDLE_TYPE})


class Bundles(Protocol):
    """What the catalogue asks of the bucket. An Adapter (GoF): the routes
    see these two calls, not S3; the tests put an in-memory one in its place."""

    async def upload_grant(self, version: str, size: int) -> Grant:
        """A grant to upload exactly `size` bytes as `version`'s bundle."""
        ...

    async def size(self, version: str) -> int | None:
        """The uploaded bundle's size, or None if it isn't there."""
        ...


def bundle_key(version: str) -> str:
    """The object's name: the version escaped as JavaScript's
    encodeURIComponent does, as Node names it."""
    return f"releases/{js_component(version)}.raucb"


class S3Bundles:
    """Bundles in Amazon S3, or in a stand-in such as the bench's S3Mock."""

    def __init__(self, *, bucket: str, client: S3Client) -> None:
        self._bucket = bucket
        self._client = client

    async def upload_grant(self, version: str, size: int) -> Grant:
        # Signing Content-Length makes the grant good for that many bytes and
        # no other: S3 refuses the rest on the signature alone. The signed
        # headers are exactly what curl -T sends (Host, Content-Length, and
        # the Content-Type the grant names), and no checksum header.
        url = await asyncio.to_thread(
            self._client.generate_presigned_url,
            "put_object",
            Params={
                "Bucket": self._bucket,
                "Key": bundle_key(version),
                "ContentType": BUNDLE_TYPE,
                "ContentLength": size,
            },
            ExpiresIn=GRANT_SECONDS,
        )
        return Grant(url=url)

    async def size(self, version: str) -> int | None:
        return await object_size(self._client, bucket=self._bucket, key=bundle_key(version))


def s3_bundles(settings: Settings) -> S3Bundles | None:
    """The bundles in the configured bucket; None without one."""
    if not settings.storage_configured or settings.storage_bucket is None:
        return None
    client = s3_client(settings)
    if client is None:
        return None
    return S3Bundles(bucket=settings.storage_bucket, client=client)
