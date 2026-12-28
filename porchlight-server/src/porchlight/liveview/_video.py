"""A doorbell's KVS channel and stream (Node's config/video.js): made when
the doorbell is issued its certificate (ensureVideo, module 8), and deleted
with the doorbell (deleteVideo, module 7). Everything else about live video
is still Node's; it moves with Live view.

Each doorbell has one signaling channel and one stream, both named
porchlight-<deviceId>, linked so that KVS's storage session can copy its
picture out to the viewers. Making them adopts whatever is already there
under the name, made by an earlier try that failed halfway, or by hand.

Deleting unlinks storage from the channel first, so neither delete finds
the other still holding on. Each step takes "not found" as done, so a
half-made pair goes too.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import Depends

from porchlight.shared.resources import Resources, resources

if TYPE_CHECKING:
    from types_boto3_kinesisvideo import KinesisVideoClient

log = logging.getLogger(__name__)

GONE = "ResourceNotFoundException"
IN_USE = "ResourceInUseException"
"""What KVS says to a create when the name is taken: made a moment ago."""
DEFAULT_REGION = "eu-west-1"

RETENTION_HOURS = 1
"""The least KVS keeps. Nothing reads the stream, but the storage session
needs one to exist, with some retention (Node's)."""


def video_name(device_id: str) -> str:
    """The channel's and the stream's name, as Node gives them."""
    return f"porchlight-{device_id}"


class Video(Protocol):
    """What Live view asks of KVS. An Adapter (GoF): the purge and the
    certificate see one call each, and the tests record them."""

    async def ensure(self, device_id: str) -> dict[str, str]:
        """Makes sure the doorbell's stream and channel exist and are linked:
        {channelArn, streamArn}, as Node stores them. Raises on anything KVS
        says but "not found" or "already there"."""
        ...

    async def delete(self, device_id: str) -> None:
        """Deletes the doorbell's channel and stream. Raises on anything but
        "not found"."""
        ...


def _gone(error: ClientError) -> bool:
    return error.response.get("Error", {}).get("Code") == GONE


class KvsVideo:
    def __init__(self, client: KinesisVideoClient) -> None:
        self._client = client

    async def ensure(self, device_id: str) -> dict[str, str]:
        name = video_name(device_id)
        stream_arn = await self._made(
            lambda: self._client.describe_stream(StreamName=name)["StreamInfo"].get("StreamARN", ""),
            lambda: self._client.create_stream(StreamName=name, DataRetentionInHours=RETENTION_HOURS).get(
                "StreamARN", ""
            ),
        )
        channel_arn = await self._made(
            lambda: self._client.describe_signaling_channel(ChannelName=name)["ChannelInfo"].get(
                "ChannelARN", ""
            ),
            lambda: self._client.create_signaling_channel(ChannelName=name, ChannelType="SINGLE_MASTER").get(
                "ChannelARN", ""
            ),
        )
        storage = await asyncio.to_thread(
            lambda: self._client.describe_media_storage_configuration(ChannelARN=channel_arn).get(
                "MediaStorageConfiguration", {}
            )
        )
        if storage.get("Status") != "ENABLED" or storage.get("StreamARN") != stream_arn:
            await asyncio.to_thread(
                lambda: self._client.update_media_storage_configuration(
                    ChannelARN=channel_arn,
                    MediaStorageConfiguration={"StreamARN": stream_arn, "Status": "ENABLED"},
                )
            )
        return {"channelArn": channel_arn, "streamArn": stream_arn}

    @staticmethod
    async def _made(describe: Callable[[], str], create: Callable[[], str]) -> str:
        """The ARN of what is there under the name, made if nothing is."""
        found = await KvsVideo._found(describe)
        if found is not None:
            return found
        try:
            return await asyncio.to_thread(create)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != IN_USE:
                raise
        return await asyncio.to_thread(describe)

    async def delete(self, device_id: str) -> None:
        name = video_name(device_id)
        channel = await self._found(
            lambda: self._client.describe_signaling_channel(ChannelName=name)["ChannelInfo"]
        )
        if channel is not None:
            arn = channel.get("ChannelARN", "")
            await self._found(
                lambda: self._client.update_media_storage_configuration(
                    ChannelARN=arn, MediaStorageConfiguration={"Status": "DISABLED"}
                )
            )
            await self._found(
                lambda: self._client.delete_signaling_channel(
                    ChannelARN=arn, CurrentVersion=channel.get("Version", "")
                )
            )
        stream = await self._found(lambda: self._client.describe_stream(StreamName=name)["StreamInfo"])
        if stream is not None:
            await self._found(
                lambda: self._client.delete_stream(
                    StreamARN=stream.get("StreamARN", ""), CurrentVersion=stream.get("Version", "")
                )
            )

    @staticmethod
    async def _found[T](call: Callable[[], T]) -> T | None:
        """The call's answer, or None for "not found"."""
        try:
            return await asyncio.to_thread(call)
        except ClientError as error:
            if _gone(error):
                return None
            raise


class NoVideo:
    """Without live video set up (Node's videoConfigured): nothing to make or delete."""

    async def ensure(self, device_id: str) -> dict[str, str]:
        raise RuntimeError("Live video through KVS is not configured")

    async def delete(self, device_id: str) -> None:
        return None


def _video(r: Resources) -> Video:
    if not r.settings.video_configured:
        return NoVideo()
    # Stubs are installed for the services used, so the others' overloads are unknown.
    client: KinesisVideoClient = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "kinesisvideo",
        region_name=r.settings.aws_region or DEFAULT_REGION,
        config=Config(connect_timeout=5, read_timeout=10, retries={"mode": "standard", "max_attempts": 3}),
    )
    return KvsVideo(client)


def video(r: Annotated[Resources, Depends(resources)]) -> Video:
    """For a route: this app's KVS (made once, on first use)."""
    return r.per_app(_video)


async def prepare_video(r: Resources, video: Video, device_id: str) -> dict[str, str] | None:
    """A doorbell's channel and stream, made after it is issued its
    certificate (Node's prepareVideo): {channelArn, streamArn}, or None when
    live video isn't set up here or KVS failed, which is logged. A channel
    not made here is made at its first live view."""
    if not r.settings.video_configured:
        return None
    try:
        return await video.ensure(device_id)
    except Exception as error:  # best-effort, see above
        log.error(
            "KVS: could not make %s's channel and stream: %s %s", device_id, type(error).__name__, error
        )
        return None


async def forget_video(video: Video, device_id: str | None) -> None:
    """A deleted doorbell's channel and stream. Best-effort, as Node: KVS
    being unreachable must not stop someone deleting their doorbell."""
    if not device_id:
        return
    try:
        await video.delete(device_id)
    except Exception as error:  # best-effort, see above
        log.error("Could not delete %s's KVS channel and stream: %s", device_id, error)
