"""Live video through Amazon Kinesis Video Streams WebRTC, in its
Multi-viewer ("storage session") mode: Node's config/video.js.

Each doorbell has one signaling channel and one stream, both named
porchlight-<deviceId>, linked so that KVS's storage session can copy its
picture out to up to three viewers and mix their voices back to it. The
doorbell joins its channel as the master with credentials from its own IoT
certificate (infra/terraform/video.tf).

The browser holds no AWS credentials. This server, after checking
membership, signs the browser a two-minute URL to the channel under a client
ID it chose, hands it TURN servers, and makes the one call a viewer can't
make for itself: JoinStorageSessionAsViewer, which gets the storage session
to send that client an offer. A signed URL carries the task role's access
key ID and session token, never its secret key, and is good for one thing:
connecting to that channel under that client ID, for two minutes.

Making the channel and stream (when the doorbell is issued its certificate,
or at its first live view) adopts whatever is already there under the name,
made by an earlier try that failed halfway, or by hand. Deleting (with the
doorbell) unlinks storage from the channel first, so neither delete finds
the other still holding on; each step takes "not found" as done, so a
half-made pair goes too.
"""

import asyncio
import hashlib
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Protocol, TypeIs, cast

import boto3
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.exceptions import ClientError
from fastapi import Depends

from porchlight.shared.resources import Resources, resources
from porchlight.shared.settings import Settings

if TYPE_CHECKING:
    from types_boto3_kinesis_video_signaling import KinesisVideoSignalingChannelsClient
    from types_boto3_kinesis_video_webrtc_storage import KinesisVideoWebRTCStorageClient
    from types_boto3_kinesisvideo import KinesisVideoClient

log = logging.getLogger(__name__)

GONE = "ResourceNotFoundException"
IN_USE = "ResourceInUseException"
"""What KVS says to a create when the name is taken: made a moment ago."""
DEFAULT_REGION = "eu-west-1"

RETENTION_HOURS = 1
"""The least KVS keeps. Nothing reads the stream, but the storage session
needs one to exist, with some retention (Node's)."""

URL_LASTS = timedelta(seconds=120)
"""How long a viewer's signed URL is good for. Only the connect needs it:
once the socket is open it stays open, so a short window costs nothing."""

ENDPOINTS_LAST = timedelta(hours=1)
"""Endpoints belong to a channel and don't move, so asking once an hour is
plenty, and it takes a call off every viewer's way in."""

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

CLIENT_ID = re.compile(r"viewer-[0-9a-f]{18}")
"""A viewer's client ID, as this server makes them: random, naming nobody."""


def new_client_id() -> str:
    return f"viewer-{secrets.token_hex(9)}"


def is_client_id(value: object) -> TypeIs[str]:
    return isinstance(value, str) and CLIENT_ID.fullmatch(value) is not None


def doorbell_video(settings: Settings, device_id: str) -> dict[str, object]:
    """Where the doorbell is to connect, for `viewer-requested`. Names, not
    ARNs: the doorbell's role reaches only porchlight-<its thing>, and its
    SDK looks the rest up itself."""
    return {
        "channel": video_name(device_id),
        "region": settings.aws_region or DEFAULT_REGION,
        "credentialsEndpoint": settings.video_credentials_endpoint,
        "roleAlias": settings.video_role_alias,
    }


@dataclass(frozen=True)
class Grant:
    """What a browser needs to connect as one viewer. The TURN credentials
    in `ice_servers` are AWS's own, short-lived and meant for the viewer,
    but still never logged."""

    url: str
    ice_servers: list[dict[str, object]]
    expires_at: datetime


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

    async def grant(self, channel_arn: str, client_id: str) -> Grant:
        """The way in for a viewer: its signed URL and TURN servers. Raises
        on anything KVS says (ClientError, with "not found" for a channel
        that is gone)."""
        ...

    async def join(self, channel_arn: str, client_id: str) -> None:
        """Tells the channel's storage session to take `client_id` on: it
        sends that client an offer. Only of use while the doorbell is live
        and the viewer's socket to the channel is open; a viewer joined
        before either is dropped, which is why the sessions decide when."""
        ...


def gone(error: Exception) -> bool:
    """Whether KVS said "not found"."""
    return isinstance(error, ClientError) and _gone(error)


def _gone(error: ClientError) -> bool:
    return error.response.get("Error", {}).get("Code") == GONE


@dataclass(frozen=True)
class _Endpoints:
    wss: str
    https: str
    webrtc: str
    at: float


class _EmptyPayloadQueryAuth(SigV4QueryAuth):
    """A presigned URL signed over the empty payload's hash, as KVS's own
    SDKs sign a channel's connect URL (and Node's signer does), rather than
    botocore's "UNSIGNED-PAYLOAD" for presigned URLs."""

    def payload(self, request: AWSRequest) -> str:
        return EMPTY_SHA256


def presigned_url(
    wss_endpoint: str,
    channel_arn: str,
    client_id: str,
    *,
    region: str,
    credentials: Any,
) -> str:
    """The URL a viewer connects to the channel with: GET wss://<endpoint>/
    with the channel and client ID in the query, signed for kinesisvideo for
    two minutes. `credentials` are botocore's frozen ones."""
    host = wss_endpoint.removeprefix("wss://").split("/", 1)[0]
    request = AWSRequest(
        method="GET",
        url=f"https://{host}/",
        params={"X-Amz-ChannelARN": channel_arn, "X-Amz-ClientId": client_id},
    )
    _EmptyPayloadQueryAuth(
        credentials, "kinesisvideo", region, expires=int(URL_LASTS.total_seconds())
    ).add_auth(request)
    # The stubs allow a request without a URL; this one was made with one.
    return "wss://" + cast(str, request.url).removeprefix("https://")


def _not_here(endpoint: str) -> Any:
    raise RuntimeError(f"No client for {endpoint} was given")


class KvsVideo:
    """`credentials` are the task role's (the SDK renews them), for signing
    viewers' URLs; `signaling_at` and `storage_at` make clients for KVS's
    two other services at a channel's endpoints. A test of making and
    deleting needs none of them."""

    def __init__(
        self,
        client: KinesisVideoClient,
        *,
        region: str = DEFAULT_REGION,
        credentials: Credentials | None = None,
        signaling_at: Callable[[str], KinesisVideoSignalingChannelsClient] = _not_here,
        storage_at: Callable[[str], KinesisVideoWebRTCStorageClient] = _not_here,
    ) -> None:
        self._client = client
        self._region = region
        self._credentials = credentials
        # Clients for KVS's two other services, at a channel's endpoints.
        self._signaling_at = signaling_at
        self._storage_at = storage_at
        self._endpoints: dict[str, _Endpoints] = {}
        self._signaling: dict[str, KinesisVideoSignalingChannelsClient] = {}
        self._storage: dict[str, KinesisVideoWebRTCStorageClient] = {}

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

    async def grant(self, channel_arn: str, client_id: str) -> Grant:
        if self._credentials is None:
            raise RuntimeError("No AWS credentials to sign a viewer in with")
        endpoints = await self._endpoints_of(channel_arn)
        signaling = self._signaling.get(endpoints.https)
        if signaling is None:
            signaling = self._signaling[endpoints.https] = self._signaling_at(endpoints.https)
        credentials = self._credentials
        turn, frozen = await asyncio.gather(
            asyncio.to_thread(
                lambda: signaling.get_ice_server_config(ChannelARN=channel_arn, ClientId=client_id)
            ),
            # Renewing the role's credentials is a call over the network.
            asyncio.to_thread(credentials.get_frozen_credentials),
        )
        url = presigned_url(endpoints.wss, channel_arn, client_id, region=self._region, credentials=frozen)
        servers: list[dict[str, object]] = [
            {"urls": f"stun:stun.kinesisvideo.{self._region}.amazonaws.com:443"}
        ]
        for server in turn.get("IceServerList", []):
            servers.append(
                {
                    "urls": server.get("Uris"),
                    "username": server.get("Username"),
                    "credential": server.get("Password"),
                }
            )
        return Grant(url=url, ice_servers=servers, expires_at=datetime.now(UTC) + URL_LASTS)

    async def join(self, channel_arn: str, client_id: str) -> None:
        endpoints = await self._endpoints_of(channel_arn)
        storage = self._storage.get(endpoints.webrtc)
        if storage is None:
            storage = self._storage[endpoints.webrtc] = self._storage_at(endpoints.webrtc)
        await asyncio.to_thread(
            lambda: storage.join_storage_session_as_viewer(channelArn=channel_arn, clientId=client_id)
        )

    async def _endpoints_of(self, channel_arn: str) -> _Endpoints:
        cached = self._endpoints.get(channel_arn)
        if cached is not None and time.monotonic() - cached.at < ENDPOINTS_LAST.total_seconds():
            return cached
        answer = await asyncio.to_thread(
            lambda: self._client.get_signaling_channel_endpoint(
                ChannelARN=channel_arn,
                SingleMasterChannelEndpointConfiguration={
                    "Protocols": ["WSS", "HTTPS", "WEBRTC"],
                    "Role": "VIEWER",
                },
            )
        )
        by = {
            each.get("Protocol"): each.get("ResourceEndpoint", "")
            for each in answer.get("ResourceEndpointList", [])
        }
        found = _Endpoints(
            wss=by.get("WSS", ""), https=by.get("HTTPS", ""), webrtc=by.get("WEBRTC", ""), at=time.monotonic()
        )
        self._endpoints[channel_arn] = found
        return found

    async def delete(self, device_id: str) -> None:
        name = video_name(device_id)
        channel = await self._found(
            lambda: self._client.describe_signaling_channel(ChannelName=name)["ChannelInfo"]
        )
        if channel is not None:
            arn = channel.get("ChannelARN", "")
            self._endpoints.pop(arn, None)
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
    """Without live video set up (Node's videoConfigured): nothing to make,
    delete, sign or join."""

    async def ensure(self, device_id: str) -> dict[str, str]:
        raise RuntimeError("Live video through KVS is not configured")

    async def delete(self, device_id: str) -> None:
        return None

    async def grant(self, channel_arn: str, client_id: str) -> Grant:
        raise RuntimeError("Live video through KVS is not configured")

    async def join(self, channel_arn: str, client_id: str) -> None:
        raise RuntimeError("Live video through KVS is not configured")


_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={"mode": "standard", "max_attempts": 3})


def _video(r: Resources) -> Video:
    if not r.settings.video_configured:
        return NoVideo()
    region = r.settings.aws_region or DEFAULT_REGION
    session = boto3.Session(region_name=region)
    # Stubs are installed for the services used, so the others' overloads are unknown.
    client: KinesisVideoClient = session.client("kinesisvideo", config=_CONFIG)  # pyright: ignore[reportUnknownMemberType]

    def signaling_at(endpoint: str) -> KinesisVideoSignalingChannelsClient:
        return session.client("kinesis-video-signaling", endpoint_url=endpoint, config=_CONFIG)  # pyright: ignore[reportUnknownMemberType]

    def storage_at(endpoint: str) -> KinesisVideoWebRTCStorageClient:
        return session.client("kinesis-video-webrtc-storage", endpoint_url=endpoint, config=_CONFIG)  # pyright: ignore[reportUnknownMemberType]

    return KvsVideo(
        client,
        region=region,
        credentials=session.get_credentials(),
        signaling_at=signaling_at,
        storage_at=storage_at,
    )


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
