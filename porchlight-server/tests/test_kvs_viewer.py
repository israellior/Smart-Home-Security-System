"""A viewer's way in at KVS (liveview/_video.py): the URL its browser opens
the channel with, signed as Node's signer (smithy's presign) and KVS's own
SDKs sign it, checked here by working the signature out by hand; and what
`grant` and `join` ask of KVS, through botocore's Stubber.
"""

import asyncio
import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

import boto3
import pytest
from botocore.credentials import Credentials
from botocore.stub import Stubber

from porchlight.liveview._video import EMPTY_SHA256, KvsVideo, is_client_id, new_client_id, presigned_url

EXAMPLE_ACCOUNT = "123456789012"
CHANNEL = f"arn:aws:kinesisvideo:eu-west-1:{EXAMPLE_ACCOUNT}:channel/porchlight-porch-1/1700000000000"
WSS = "wss://v-1a2b3c4d.kinesisvideo.eu-west-1.amazonaws.com"
HTTPS = "https://r-1a2b3c4d.kinesisvideo.eu-west-1.amazonaws.com"
WEBRTC = "https://w-1a2b3c4d.kinesisvideo.eu-west-1.amazonaws.com"
KEY_ID, SECRET, TOKEN = "ASIAVIEWEREXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYVIEWERKEY", "the-session-token"


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def _encoded(value: str) -> str:
    return quote(value, safe="-_.~")


def signature_by_hand(url: str, *, secret: str, region: str) -> str:
    """SigV4 for a presigned GET, worked out from the URL's own query."""
    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params.pop("X-Amz-Signature")
    query = "&".join(f"{_encoded(k)}={_encoded(v)}" for k, v in sorted(params.items()))
    canonical = "\n".join(["GET", "/", query, f"host:{parts.hostname}", "", "host", EMPTY_SHA256])
    when = params["X-Amz-Date"]
    scope = f"{when[:8]}/{region}/kinesisvideo/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", when, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(
        _hmac(_hmac(_hmac(f"AWS4{secret}".encode(), when[:8]), region), "kinesisvideo"), "aws4_request"
    )
    return hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()


def test_the_viewers_url_is_signed_over_the_empty_payload_for_two_minutes() -> None:
    client_id = new_client_id()
    credentials = Credentials(KEY_ID, SECRET, TOKEN).get_frozen_credentials()

    url = presigned_url(WSS, CHANNEL, client_id, region="eu-west-1", credentials=credentials)

    parts = urlsplit(url)
    assert (parts.scheme, parts.hostname, parts.path) == ("wss", urlsplit(WSS).hostname, "/")
    params = dict(parse_qsl(parts.query))
    assert params["X-Amz-ChannelARN"] == CHANNEL
    assert params["X-Amz-ClientId"] == client_id
    assert params["X-Amz-Algorithm"] == "AWS4-HMAC-SHA256"
    assert params["X-Amz-Expires"] == "120"
    assert params["X-Amz-SignedHeaders"] == "host"
    assert params["X-Amz-Security-Token"] == TOKEN
    assert params["X-Amz-Credential"].startswith(f"{KEY_ID}/")
    assert params["X-Amz-Credential"].endswith("/eu-west-1/kinesisvideo/aws4_request")
    signed_at = datetime.strptime(params["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    assert abs(datetime.now(UTC) - signed_at) < timedelta(minutes=1)

    assert params["X-Amz-Signature"] == signature_by_hand(url, secret=SECRET, region="eu-west-1")


def test_a_client_id_is_the_servers_own_shape() -> None:
    made = {new_client_id() for _ in range(50)}
    assert len(made) == 50
    assert all(is_client_id(each) for each in made)
    for other in (
        "viewer-",
        "viewer-" + "0" * 17,
        "viewer-" + "G" * 18,
        "master",
        7,
        None,
        "viewer-" + "0" * 19,
    ):
        assert not is_client_id(other)


def _kvs() -> tuple[Any, Stubber]:
    client = boto3.client("kinesisvideo", region_name="eu-west-1")  # pyright: ignore[reportUnknownMemberType]
    return client, Stubber(client)


def _signaling() -> tuple[Any, Stubber]:
    client = boto3.client("kinesis-video-signaling", region_name="eu-west-1", endpoint_url=HTTPS)  # pyright: ignore[reportUnknownMemberType]
    return client, Stubber(client)


def _storage() -> tuple[Any, Stubber]:
    client = boto3.client("kinesis-video-webrtc-storage", region_name="eu-west-1", endpoint_url=WEBRTC)  # pyright: ignore[reportUnknownMemberType]
    return client, Stubber(client)


ENDPOINTS = {
    "ResourceEndpointList": [
        {"Protocol": "WSS", "ResourceEndpoint": WSS},
        {"Protocol": "HTTPS", "ResourceEndpoint": HTTPS},
        {"Protocol": "WEBRTC", "ResourceEndpoint": WEBRTC},
    ]
}
ASKED_FOR = {
    "ChannelARN": CHANNEL,
    "SingleMasterChannelEndpointConfiguration": {"Protocols": ["WSS", "HTTPS", "WEBRTC"], "Role": "VIEWER"},
}


def test_a_grant_is_a_signed_url_and_turn_servers_and_the_endpoints_are_asked_for_once() -> None:
    kvs, kvs_stub = _kvs()
    signaling, signaling_stub = _signaling()
    storage, storage_stub = _storage()
    kvs_stub.add_response("get_signaling_channel_endpoint", ENDPOINTS, ASKED_FOR)
    turn = {
        "IceServerList": [
            {
                "Uris": ["turn:1.2.3.4:443?transport=udp"],
                "Username": "1700000000:x",
                "Password": "p",
                "Ttl": 300,
            }
        ]
    }
    signaling_stub.add_response(
        "get_ice_server_config", turn, {"ChannelARN": CHANNEL, "ClientId": "viewer-a"}
    )
    signaling_stub.add_response(
        "get_ice_server_config", turn, {"ChannelARN": CHANNEL, "ClientId": "viewer-b"}
    )
    storage_stub.add_response(
        "join_storage_session_as_viewer", {}, {"channelArn": CHANNEL, "clientId": "viewer-a"}
    )
    made: list[str] = []

    def signaling_at(endpoint: str) -> Any:
        made.append(endpoint)
        return signaling

    def storage_at(endpoint: str) -> Any:
        made.append(endpoint)
        return storage

    video = KvsVideo(
        kvs,
        region="eu-west-1",
        credentials=Credentials(KEY_ID, SECRET, TOKEN),
        signaling_at=signaling_at,
        storage_at=storage_at,
    )

    async def scenario() -> list[Any]:
        first = await video.grant(CHANNEL, "viewer-a")
        second = await video.grant(CHANNEL, "viewer-b")
        await video.join(CHANNEL, "viewer-a")
        return [first, second]

    with kvs_stub, signaling_stub, storage_stub:
        first, _ = asyncio.run(scenario())
    for stub in (kvs_stub, signaling_stub, storage_stub):
        stub.assert_no_pending_responses()

    assert made == [HTTPS, WEBRTC], "a client per endpoint, made once"
    assert first.url.startswith(f"{WSS}/?")
    assert first.ice_servers == [
        {"urls": "stun:stun.kinesisvideo.eu-west-1.amazonaws.com:443"},
        {"urls": ["turn:1.2.3.4:443?transport=udp"], "username": "1700000000:x", "credential": "p"},
    ]
    assert timedelta(seconds=115) < first.expires_at - datetime.now(UTC) <= timedelta(seconds=120)


def test_no_credentials_is_no_grant() -> None:
    kvs, _ = _kvs()
    with pytest.raises(RuntimeError):
        asyncio.run(KvsVideo(kvs).grant(CHANNEL, "viewer-a"))


def test_a_deleted_channel_is_asked_for_afresh() -> None:
    """Its endpoints go with it, so a channel made again under the name isn't
    looked for where the old one was."""
    kvs, stub = _kvs()
    storage, storage_stub = _storage()
    stub.add_response("get_signaling_channel_endpoint", ENDPOINTS, ASKED_FOR)
    stub.add_response(
        "describe_signaling_channel",
        {"ChannelInfo": {"ChannelARN": CHANNEL, "Version": "v1"}},
        {"ChannelName": "porchlight-porch-1"},
    )
    stub.add_response(
        "update_media_storage_configuration",
        {},
        {"ChannelARN": CHANNEL, "MediaStorageConfiguration": {"Status": "DISABLED"}},
    )
    stub.add_response("delete_signaling_channel", {}, {"ChannelARN": CHANNEL, "CurrentVersion": "v1"})
    stub.add_client_error("describe_stream", "ResourceNotFoundException")
    stub.add_response("get_signaling_channel_endpoint", ENDPOINTS, ASKED_FOR)
    for _ in range(2):
        storage_stub.add_response(
            "join_storage_session_as_viewer", {}, {"channelArn": CHANNEL, "clientId": "viewer-a"}
        )
    video = KvsVideo(kvs, storage_at=lambda endpoint: storage)

    async def scenario() -> None:
        await video.join(CHANNEL, "viewer-a")
        await video.delete("porch-1")
        await video.join(CHANNEL, "viewer-a")

    with stub, storage_stub:
        asyncio.run(scenario())
    stub.assert_no_pending_responses()
