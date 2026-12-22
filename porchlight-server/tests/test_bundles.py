"""The bundles in the bucket: the upload grant's shape, which real S3 checks
and the bench's S3Mock doesn't, and reading a bundle's size. Nothing here
reaches S3: signing happens locally, and the size calls are stubbed."""

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from pydantic import SecretStr

from porchlight.shared.settings import Settings
from porchlight.updates._bundles import BUNDLE_TYPE, S3Bundles, bundle_key, s3_bundles

BUCKET = "porchlight-storage-example"


def aws(**values: object) -> Settings:
    return Settings(
        mongodb_uri=SecretStr("mongodb://unused"),
        storage_bucket=BUCKET,
        aws_region="eu-west-1",
        storage_access_key_id="AKIDEXAMPLE",
        storage_secret_access_key=SecretStr("not-a-secret"),
        **values,  # pyright: ignore[reportArgumentType]
    )


def bundles(settings: Settings) -> S3Bundles:
    made = s3_bundles(settings)
    assert made is not None
    return made


def test_the_grant_is_for_exactly_one_bundle_of_one_size() -> None:
    grant = asyncio.run(bundles(aws()).upload_grant("release-14", 93_000_000))

    url = urlsplit(grant.url)
    query = parse_qs(url.query)
    # The bucket's own regional address, as Node's SDK gives.
    assert url.netloc == f"{BUCKET}.s3.eu-west-1.amazonaws.com"
    assert url.path == "/releases/release-14.raucb"
    # What curl -T sends, and nothing it doesn't: no checksum header.
    assert query["X-Amz-SignedHeaders"] == ["content-length;content-type;host"]
    assert not [name for name in query if "checksum" in name.lower()]
    assert query["X-Amz-Expires"] == ["900"]
    assert (grant.method, grant.headers) == ("PUT", {"Content-Type": BUNDLE_TYPE})


def test_a_stand_in_gets_the_bucket_in_the_path() -> None:
    bench = aws(storage_endpoint="http://127.0.0.1:9090")

    grant = asyncio.run(bundles(bench).upload_grant("release-14", 10))

    assert grant.url.startswith(f"http://127.0.0.1:9090/{BUCKET}/releases/release-14.raucb?")


def test_the_version_is_escaped_as_javascript_escapes_it() -> None:
    assert bundle_key("a b/c") == "releases/a%20b%2Fc.raucb"
    assert bundle_key("it's(1)!*~") == "releases/it's(1)!*~.raucb"


def test_without_a_bucket_there_are_no_bundles() -> None:
    assert s3_bundles(Settings(mongodb_uri=SecretStr("mongodb://unused"))) is None
    assert s3_bundles(Settings(mongodb_uri=SecretStr("mongodb://unused"), storage_bucket=BUCKET)) is None


def _stubbed() -> tuple[S3Bundles, Stubber]:
    store = bundles(aws())
    return store, Stubber(store._client)  # pyright: ignore[reportPrivateUsage]


def test_the_size_is_what_the_bucket_says() -> None:
    store, stub = _stubbed()
    stub.add_response(
        "head_object", {"ContentLength": 1234}, {"Bucket": BUCKET, "Key": "releases/release-14.raucb"}
    )

    with stub:
        assert asyncio.run(store.size("release-14")) == 1234


def test_a_bundle_not_there_has_no_size() -> None:
    store, stub = _stubbed()
    stub.add_client_error("head_object", "404", "Not Found", http_status_code=404)

    with stub:
        assert asyncio.run(store.size("release-14")) is None


def test_a_refusal_is_an_error_not_a_missing_bundle() -> None:
    """Without permission to list the bucket, S3 says 403 for a missing
    object too; that's a mistake in the role, not an answer."""
    store, stub = _stubbed()
    stub.add_client_error("head_object", "403", "Forbidden", http_status_code=403)

    with stub, pytest.raises(ClientError):
        asyncio.run(store.size("release-14"))


def test_a_signing_key_comes_in_a_pair() -> None:
    with pytest.raises(ValueError, match="go together"):
        Settings(mongodb_uri=SecretStr("mongodb://unused"), storage_access_key_id="AKIDEXAMPLE")
