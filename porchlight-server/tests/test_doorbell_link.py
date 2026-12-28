"""The link to the doorbells (IoT Core's publish API), and who signs the
faces' photo links. Nothing here reaches AWS: publishing is stubbed, and
signing happens locally."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.stub import Stubber
from pydantic import SecretStr

from porchlight.doorbells._photos import s3_photo_bucket
from porchlight.events._bucket import s3_clip_bucket
from porchlight.shared.doorbell_link import (
    FAILED,
    OFFLINE,
    SENT,
    IotCoreLink,
    NoLink,
    endpoint_host,
    in_parts,
    iot_core_link,
)
from porchlight.shared.settings import Settings
from porchlight.updates._bundles import s3_bundles
from tests.conftest import ROLE_KEY_ID

ENDPOINT = "a1b2c3-ats.iot.eu-west-1.amazonaws.com"
STORAGE_KEY_ID = "AKIDSTORAGEEXAMPLE"

LIST: dict[str, Any] = {
    "type": "faces-sync",
    "revision": 4,
    "people": [
        {"id": "p_aaaaaaaaa", "photos": [{"id": "f_aaaaaaaaa", "url": "https://photos.example/a"}]},
        {"id": "p_bbbbbbbbb", "photos": []},
    ],
}


def settings(**values: object) -> Settings:
    return Settings(mongodb_uri=SecretStr("mongodb://unused"), **values)  # pyright: ignore[reportArgumentType]


def stubbed() -> tuple[IotCoreLink, Stubber]:
    link = iot_core_link(settings(iot_data_endpoint=ENDPOINT, aws_region="eu-west-1"))
    assert isinstance(link, IotCoreLink)
    return link, Stubber(link._client)  # pyright: ignore[reportPrivateUsage]


def test_the_list_goes_one_person_per_message_at_qos_1_held_ten_minutes() -> None:
    link, stub = stubbed()
    for part in in_parts(LIST):
        stub.add_response(
            "publish",
            {},
            {
                "topic": "porchlight/porch-1/down/faces-sync",
                "qos": 1,
                "payload": json.dumps(part, separators=(",", ":")).encode(),
                "messageExpiry": 600,
            },
        )

    with stub:
        assert asyncio.run(link.send("porch-1", LIST, online=True)) == SENT
    stub.assert_no_pending_responses()


def test_the_parts_say_which_of_how_many() -> None:
    parts = in_parts(LIST)

    assert [(p["part"], p["parts"], p["revision"]) for p in parts] == [(1, 2, 4), (2, 2, 4)]
    assert [p["people"] for p in parts] == [[LIST["people"][0]], [LIST["people"][1]]]  # pyright: ignore[reportIndexIssue]
    assert list(parts[0]) == ["type", "revision", "part", "parts", "people"]


def test_an_empty_list_is_still_one_part() -> None:
    assert in_parts({"type": "faces-sync", "revision": 9, "people": []}) == [
        {"type": "faces-sync", "revision": 9, "part": 1, "parts": 1, "people": []}
    ]


@pytest.mark.parametrize(("device_id", "online"), [("porch-1", False), (None, True), ("", True)])
def test_the_list_never_goes_to_a_doorbell_that_is_away_or_has_no_hardware(
    device_id: str | None, online: bool
) -> None:
    link, stub = stubbed()

    with stub:
        assert asyncio.run(link.send(device_id, LIST, online=online)) == OFFLINE


def test_a_refused_publish_is_logged_without_what_was_in_it(caplog: pytest.LogCaptureFixture) -> None:
    link, stub = stubbed()
    stub.add_client_error("publish", "ForbiddenException", "not allowed", http_status_code=403)

    with stub, caplog.at_level(logging.ERROR):
        assert asyncio.run(link.send("porch-1", LIST, online=True)) == FAILED

    assert "Could not publish faces-sync to porch-1" in caplog.text
    assert "photos.example" not in caplog.text


def test_a_command_without_a_rule_is_a_mistake_not_a_delivery() -> None:
    link, _ = stubbed()

    with pytest.raises(ValueError, match="No delivery rule"):
        asyncio.run(link.send("porch-1", {"type": "call-end"}, online=True))
    with pytest.raises(ValueError, match="No delivery rule"):
        asyncio.run(NoLink().send("porch-1", {"type": "made-up"}, online=True))


def test_without_an_endpoint_every_doorbell_is_offline() -> None:
    link = iot_core_link(settings())

    assert isinstance(link, NoLink)
    assert asyncio.run(link.send("porch-1", LIST, online=True)) == OFFLINE


@pytest.mark.parametrize("given", [ENDPOINT, f"https://{ENDPOINT}", f"https://{ENDPOINT}//"])
def test_the_endpoint_is_taken_as_node_takes_it(given: str) -> None:
    link = iot_core_link(settings(iot_data_endpoint=given))

    assert endpoint_host(given) == ENDPOINT
    assert isinstance(link, IotCoreLink)
    assert link._client.meta.endpoint_url == f"https://{ENDPOINT}"  # pyright: ignore[reportPrivateUsage]


# Who signs


def aws(**values: object) -> Settings:
    """As in production: a bucket and region, and the storage user's key."""
    return settings(
        storage_bucket="porchlight-storage-example",
        aws_region="eu-west-1",
        storage_access_key_id=STORAGE_KEY_ID,
        storage_secret_access_key=SecretStr("not-a-secret"),
        **values,
    )


def signer_of(url: str) -> str:
    return parse_qs(urlsplit(url).query)["X-Amz-Credential"][0].split("/")[0]


def test_a_photo_link_is_signed_with_the_storage_key_for_two_hours() -> None:
    bucket = s3_photo_bucket(aws())
    assert bucket is not None

    url = asyncio.run(bucket.link("faces/porch-1/p_aaaaaaaaa/f_aaaaaaaaa.jpg"))

    assert signer_of(url) == STORAGE_KEY_ID
    assert parse_qs(urlsplit(url).query)["X-Amz-Expires"] == ["7200"]
    assert urlsplit(url).path == "/faces/porch-1/p_aaaaaaaaa/f_aaaaaaaaa.jpg"


def test_clips_and_bundles_keep_the_task_role_beside_the_key() -> None:
    clips = s3_clip_bucket(aws())
    bundles = s3_bundles(aws())
    assert clips is not None
    assert bundles is not None

    playback = asyncio.run(clips.playback("porch-1", "e1", at=datetime.now(UTC)))
    grant = asyncio.run(bundles.upload_grant("release-27", 10))

    assert signer_of(playback.url) == ROLE_KEY_ID
    assert signer_of(grant.url) == ROLE_KEY_ID


def test_a_stand_in_signs_everything_with_the_key() -> None:
    bench = aws(storage_endpoint="http://127.0.0.1:9090")
    clips, photos = s3_clip_bucket(bench), s3_photo_bucket(bench)
    assert clips is not None
    assert photos is not None

    playback = asyncio.run(clips.playback("porch-1", "e1", at=datetime.now(UTC)))

    assert signer_of(playback.url) == STORAGE_KEY_ID
    assert signer_of(asyncio.run(photos.link("faces/k.jpg"))) == STORAGE_KEY_ID


def test_without_the_key_photo_links_are_signed_by_the_role_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        bucket = s3_photo_bucket(settings(storage_bucket="b", aws_region="eu-west-1"))
    assert bucket is not None

    assert signer_of(asyncio.run(bucket.link("faces/k.jpg"))) == ROLE_KEY_ID
    assert "may stop working before their two hours" in caplog.text


# The doorbell commands (module 5)


@pytest.mark.parametrize(
    ("message", "expiry"),
    [
        (
            {"type": "update", "version": "r28", "url": "https://b.example/r28", "bytes": 9, "sha256": "ab"},
            600,
        ),
        ({"type": "wifi-scan"}, 60),
        ({"type": "wifi-join", "id": "m1", "ssid": "Cafe", "psk": "correct horse"}, 60),
    ],
    ids=["update", "wifi-scan", "wifi-join"],
)
def test_a_command_goes_whole_on_its_own_topic_with_nodes_expiry(
    message: dict[str, Any], expiry: int
) -> None:
    link, stub = stubbed()
    stub.add_response(
        "publish",
        {},
        {
            "topic": f"porchlight/porch-1/down/{message['type']}",
            "qos": 1,
            "payload": json.dumps(message, separators=(",", ":")).encode(),
            "messageExpiry": expiry,
        },
    )

    with stub:
        assert asyncio.run(link.send("porch-1", message, online=True)) == SENT
    stub.assert_no_pending_responses()


@pytest.mark.parametrize("kind", ["update", "wifi-scan", "wifi-join"])
def test_no_command_goes_to_a_doorbell_that_is_away(kind: str) -> None:
    link, stub = stubbed()

    with stub:
        assert asyncio.run(link.send("porch-1", {"type": kind}, online=False)) == OFFLINE
    stub.assert_no_pending_responses()


def test_a_refused_move_is_logged_without_the_password(caplog: pytest.LogCaptureFixture) -> None:
    link, stub = stubbed()
    stub.add_client_error("publish", service_error_code="ForbiddenException", http_status_code=403)

    with stub, caplog.at_level(logging.DEBUG):
        delivery = asyncio.run(
            link.send(
                "porch-1",
                {"type": "wifi-join", "id": "m1", "ssid": "Cafe", "psk": "s3cret-pass"},
                online=True,
            )
        )

    assert delivery == FAILED
    assert "Could not publish wifi-join to porch-1" in caplog.text
    assert "s3cret-pass" not in caplog.text


def test_an_update_download_link_is_signed_with_the_storage_key_for_two_hours() -> None:
    bundles = s3_bundles(aws())
    assert bundles is not None

    url = asyncio.run(bundles.download_link("release-28"))

    assert signer_of(url) == STORAGE_KEY_ID
    assert parse_qs(urlsplit(url).query)["X-Amz-Expires"] == ["7200"]
    assert urlsplit(url).path == "/releases/release-28.raucb"


def test_without_the_key_download_links_are_signed_by_the_role_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        bundles = s3_bundles(settings(storage_bucket="b", aws_region="eu-west-1"))
    assert bundles is not None

    assert signer_of(asyncio.run(bundles.download_link("r28"))) == ROLE_KEY_ID
    assert "Update download links are signed with the task role" in caplog.text
