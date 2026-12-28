"""The bucket Node and this server share: the doorbells' clips (pending/ and
clips/), their software bundles (releases/) and the faces' photos (faces/).

The S3 client is made here, the way Node's config/storage.js makes its own,
so every module signs and asks the same way. Each module keeps its own part
of the bucket behind its own Adapter, with a client of its own. The task
role signs, except a link that must last hours (signs_with_key).
"""

import asyncio
from typing import TYPE_CHECKING
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from porchlight.shared.settings import Settings

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

DELETES_AT_ONCE = 16
"""How many DeleteObject calls a module sends at once when it clears a
doorbell's clips or a person's photos: one call per key, as Node does,
since the batch call needs a checksum header."""

POOL = 2 * DELETES_AT_ONCE
"""Connections a client keeps open: a batch of deletes and the requests
beside it. Past the pool, urllib3 opens a connection for each extra call
and throws it away after, logging that it did."""


def signs_with_key(settings: Settings, *, lasting: bool = False) -> bool:
    """Whether a client signs with the storage user's key rather than the
    task role: always for a stand-in (it knows no role), and in AWS only for
    a `lasting` client, whose links must outlive the role's credentials.
    Never without a key."""
    has_key = settings.storage_access_key_id is not None
    return has_key and (settings.storage_endpoint is not None or lasting)


def s3_client(settings: Settings, *, lasting: bool = False) -> S3Client | None:
    """A client for the configured bucket; None without one. Signs with the
    task role on ECS (the SDK finds it), or with the storage user's key: for a
    stand-in such as the bench's S3Mock, and for a `lasting` client (see
    signs_with_key and Settings.storage_access_key_id)."""
    if not settings.storage_configured:
        return None
    with_key = signs_with_key(settings, lasting=lasting)
    secret = settings.storage_secret_access_key if with_key else None
    # Stubs are installed for S3 alone, so the other services' overloads are unknown.
    return boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "s3",
        region_name=settings.aws_region or "us-east-1",
        endpoint_url=settings.storage_endpoint,
        aws_access_key_id=settings.storage_access_key_id if with_key else None,
        aws_secret_access_key=secret.get_secret_value() if secret else None,
        config=Config(
            signature_version="s3v4",
            # The bucket's own regional address, as Node's SDK gives; a
            # stand-in at an IP address needs the bucket in the path.
            s3={"addressing_style": "path" if settings.storage_endpoint else "virtual"},
            # As in Node: no checksum header is ever signed into a grant, so a
            # client that doesn't send one (the doorbell's urllib, curl -T)
            # isn't refused on the signature.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            connect_timeout=5,
            read_timeout=10,
            retries={"mode": "standard", "max_attempts": 3},
            max_pool_connections=POOL,
        ),
    )


def js_component(text: str) -> str:
    """`text` escaped as JavaScript's encodeURIComponent escapes it, which is
    how Node names objects after an id a client chose: one safe path segment,
    and a UUID unchanged."""
    return quote(text, safe="!*'()")


async def object_size(client: S3Client, *, bucket: str, key: str) -> int | None:
    """An object's size, or None if it isn't there."""
    try:
        head = await asyncio.to_thread(client.head_object, Bucket=bucket, Key=key)
    except ClientError as error:
        # Not there is an answer, not a failure. S3 says 404 only to a caller
        # who may list the bucket, and 403 to anyone else, so a 403 here is a
        # missing permission, and an error.
        if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return None
        raise
    return head["ContentLength"]
