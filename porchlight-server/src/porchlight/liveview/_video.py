"""A doorbell's KVS channel and stream, deleted with the doorbell (Node's
config/video.js, deleteVideo). Making them, and everything else about live
video, is still Node's; it moves with Live view.

Storage is unlinked from the channel first, so neither delete finds the
other still holding on. Each step takes "not found" as done, so a half-made
pair goes too.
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
DEFAULT_REGION = "eu-west-1"


def video_name(device_id: str) -> str:
    """The channel's and the stream's name, as Node gives them."""
    return f"porchlight-{device_id}"


class Video(Protocol):
    """What Live view asks of KVS. An Adapter (GoF): the purge sees one call,
    and the tests record it."""

    async def delete(self, device_id: str) -> None:
        """Deletes the doorbell's channel and stream. Raises on anything but
        "not found"."""
        ...


def _gone(error: ClientError) -> bool:
    return error.response.get("Error", {}).get("Code") == GONE


class KvsVideo:
    def __init__(self, client: KinesisVideoClient) -> None:
        self._client = client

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
    """Without live video set up (Node's videoConfigured): nothing to delete."""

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


async def forget_video(video: Video, device_id: str | None) -> None:
    """A deleted doorbell's channel and stream. Best-effort, as Node: KVS
    being unreachable must not stop someone deleting their doorbell."""
    if not device_id:
        return
    try:
        await video.delete(device_id)
    except Exception as error:  # best-effort, see above
        log.error("Could not delete %s's KVS channel and stream: %s", device_id, error)
