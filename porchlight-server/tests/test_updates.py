"""/api/releases, in-process, with a real database and an in-memory bucket.

The contract tests pin what Node answers. These add what they can't see from
outside: the stored documents (Node's rollout reads them every five
minutes), the indexes, the JavaScript edge cases of Node's checks, and
rolling the fleet back (quirk 10), which Node doesn't do.
"""

import asyncio
import hashlib
import secrets
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from pymongo.database import Database

from porchlight.shared.database import js_time
from porchlight.updates._bundles import Grant
from porchlight.updates._releases import Releases
from porchlight.updates._routes import (
    BAD_NOTES,
    BAD_SIZE,
    BAD_VERSION,
    NO_STORAGE,
    NO_SUCH_RELEASE,
    NOT_AUTHORISED,
    NOT_CONFIGURED,
    NOT_UPLOADED,
    bundles,
)
from tests.helpers import FakeNetwork, SignedInAs, running, settings

TOKEN = "a-test-release-token"  # noqa: S105  # only ever this test's
BUILD_MACHINE = {"Authorization": f"Bearer {TOKEN}"}
RELEASES = "/api/releases"
NODES_FIELDS = {
    "_id",
    "version",
    "notes",
    "bytes",
    "sha256",
    "status",
    "publishedAt",
    "createdAt",
    "updatedAt",
    "__v",
}


@dataclass
class FakeBucket:
    """The bucket's releases/, in memory: what's been uploaded, by version."""

    uploaded: dict[str, int] = field(default_factory=dict[str, int])

    async def upload_grant(self, version: str, size: int) -> Grant:
        return Grant(url=f"https://bucket.example/releases/{version}.raucb?for={size}")

    async def size(self, version: str) -> int | None:
        return self.uploaded.get(version)


@pytest.fixture
def bucket() -> FakeBucket:
    return FakeBucket()


def _with_bucket(client: TestClient, bucket: FakeBucket | None) -> TestClient:
    cast(FastAPI, client.app).dependency_overrides[bundles] = lambda: bucket
    return client


@pytest.fixture
def api(
    mongodb_uri: str, network: FakeNetwork, signed_in: SignedInAs, bucket: FakeBucket
) -> Iterator[TestClient]:
    """The api with a release token and a bucket, and a caller who is signed in."""
    with running(settings(mongodb_uri, release_token=SecretStr(TOKEN)), network, signed_in) as client:
        yield _with_bucket(client, bucket)


def new_version() -> str:
    return f"ut-{secrets.token_hex(5)}"


def about(
    version: str | None = None, size: int = 2048, notes: str | None = "Clearer Wi-Fi signal"
) -> dict[str, Any]:
    data = secrets.token_bytes(8)
    body: dict[str, Any] = {
        "version": version or new_version(),
        "bytes": size,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if notes is not None:
        body["notes"] = notes
    return body


def register(api: TestClient, body: object, headers: dict[str, str] = BUILD_MACHINE) -> Any:
    return api.post(RELEASES, json=body, headers=headers)


def publish(api: TestClient, version: str) -> Any:
    return api.post(f"{RELEASES}/{version}/publish", headers=BUILD_MACHINE)


def published(api: TestClient, bucket: FakeBucket, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """All three steps; the release as the server answers it."""
    body = body or about()
    assert register(api, body).status_code in (200, 201)
    bucket.uploaded[body["version"]] = body["bytes"]
    answer = publish(api, body["version"])
    assert answer.status_code == 200, answer.text
    return answer.json()["release"]


def stored(db: Database[dict[str, Any]], version: str) -> dict[str, Any]:
    found = db["releases"].find_one({"version": version})
    assert found is not None
    return found


def latest_version(api: TestClient) -> str | None:
    release = api.get(f"{RELEASES}/latest").json()["release"]
    return release and release["version"]


# What's stored


def test_a_registered_release_is_stored_as_nodes_model_has_it(
    api: TestClient, db: Database[dict[str, Any]]
) -> None:
    body = about(notes="  Faster live view\n")

    answer = register(api, body)

    assert answer.status_code == 201
    assert answer.json() == {
        "url": f"https://bucket.example/releases/{body['version']}.raucb?for=2048",
        "method": "PUT",
        "headers": {"Content-Type": "application/octet-stream"},
    }
    release = stored(db, body["version"])
    assert set(release) == NODES_FIELDS
    assert (release["notes"], release["bytes"], release["sha256"]) == (
        "Faster live view",
        2048,
        body["sha256"],
    )
    assert (release["status"], release["publishedAt"], release["__v"]) == ("uploading", None, 0)
    assert isinstance(release["createdAt"], datetime)
    assert release["createdAt"] == release["updatedAt"]


def test_registering_again_replaces_it_and_keeps_when_it_was_made(
    api: TestClient, db: Database[dict[str, Any]]
) -> None:
    first = about(notes="First try")
    register(api, first)
    made = stored(db, first["version"])["createdAt"]

    second = about(first["version"], size=4096, notes="Second try")
    assert register(api, second).status_code == 201

    release = stored(db, first["version"])
    assert (release["notes"], release["bytes"], release["sha256"]) == ("Second try", 4096, second["sha256"])
    assert release["createdAt"] == made
    assert release["updatedAt"] >= made
    assert db["releases"].count_documents({"version": first["version"]}) == 1


def test_publishing_stores_when_and_answers_it_as_node_does(
    api: TestClient, bucket: FakeBucket, db: Database[dict[str, Any]]
) -> None:
    release = published(api, bucket, about(notes="Faster live view"))

    document = stored(db, release["version"])
    assert document["status"] == "published"
    assert document["publishedAt"] == document["updatedAt"]
    assert release == {
        "version": document["version"],
        "notes": "Faster live view",
        "publishedAt": js_time(document["publishedAt"]),
    }
    assert release["publishedAt"].endswith("Z")


def test_the_indexes_are_nodes(api: TestClient, db: Database[dict[str, Any]]) -> None:
    indexes = {index["name"]: index for index in db["releases"].list_indexes()}

    assert indexes["version_1"]["key"] == {"version": 1}
    assert indexes["version_1"]["unique"] is True
    assert indexes["status_1_publishedAt_-1"]["key"] == {"status": 1, "publishedAt": -1}
    assert "unique" not in indexes["status_1_publishedAt_-1"]


def test_nodes_own_indexes_are_left_as_they_are(
    mongodb_uri: str, network: FakeNetwork, db: Database[dict[str, Any]]
) -> None:
    """Made first the way Mongoose makes them; starting changes nothing."""
    collection = db["releases"]
    collection.drop()
    collection.create_index("version", name="version_1", unique=True, background=True)
    collection.create_index(
        [("status", 1), ("publishedAt", -1)], name="status_1_publishedAt_-1", background=True
    )
    before = list(collection.list_indexes())

    with running(settings(mongodb_uri), network, None) as client:
        assert client.get("/api/health").status_code == 200

    assert list(collection.list_indexes()) == before


# What the app sees


def test_the_latest_needs_a_sign_in(mongodb_uri: str, network: FakeNetwork) -> None:
    with running(settings(mongodb_uri), network, None) as client:
        assert client.get(f"{RELEASES}/latest").status_code == 401


def test_a_release_still_uploading_is_not_the_latest(api: TestClient, bucket: FakeBucket) -> None:
    current = published(api, bucket)

    register(api, about())

    assert latest_version(api) == current["version"]


# Node's checks, as JavaScript makes them


def test_a_whole_number_written_with_a_point_is_a_size(api: TestClient, db: Database[dict[str, Any]]) -> None:
    """JSON's 2048.0 is 2048 to JavaScript."""
    body = about()
    body["bytes"] = 2048.0

    assert register(api, body).status_code == 201
    assert stored(db, body["version"])["bytes"] == 2048


@pytest.mark.parametrize("size", [True, "2048", 2048.5, 0, None])
def test_a_size_must_be_a_whole_number_of_bytes(api: TestClient, size: object) -> None:
    body = about()
    body["bytes"] = size

    answer = register(api, body)

    assert (answer.status_code, answer.json()) == (400, {"error": BAD_SIZE})


@pytest.mark.parametrize("version", ["v14\n", "\nv14", "v14 ", "ü14"])
def test_a_version_is_matched_whole(api: TestClient, version: str) -> None:
    answer = register(api, about(version))

    assert (answer.status_code, answer.json()) == (400, {"error": BAD_VERSION})


def test_a_body_that_isnt_an_object_has_no_version(api: TestClient) -> None:
    answer = register(api, [about()])

    assert (answer.status_code, answer.json()) == (400, {"error": BAD_VERSION})


def test_notes_are_counted_as_javascript_counts_them(api: TestClient) -> None:
    """In UTF-16 units: an emoji is two."""
    assert register(api, about(notes="🔔" * 1000)).status_code == 201

    answer = register(api, about(notes="🔔" * 1000 + "!"))

    assert (answer.status_code, answer.json()) == (400, {"error": BAD_NOTES})


def test_notes_set_to_null_are_refused(api: TestClient) -> None:
    body = about()
    body["notes"] = None

    assert register(api, body).json() == {"error": BAD_NOTES}


def test_notes_are_trimmed_as_javascript_trims_them(api: TestClient, db: Database[dict[str, Any]]) -> None:
    # A byte order mark and a line separator in front, an ideographic space behind.
    trimmed = about(notes=chr(0xFEFF) + chr(0x2028) + " Faster " + chr(0x3000))
    kept = about(notes="\x1cFaster")

    register(api, trimmed)
    register(api, kept)

    assert stored(db, trimmed["version"])["notes"] == "Faster"
    assert stored(db, kept["version"])["notes"] == "\x1cFaster"


# Who may publish


@pytest.mark.parametrize(
    "authorization",
    ["", f"bearer {TOKEN}", f"Bearer  {TOKEN}", f"Basic {TOKEN}", "Bearer not-the-token", f"Bearer {TOKEN}x"],
)
def test_only_the_token_as_a_bearer_may_publish(api: TestClient, authorization: str) -> None:
    answer = register(api, about(), headers={"Authorization": authorization})

    assert (answer.status_code, answer.json()) == (401, {"error": NOT_AUTHORISED})


def test_words_after_the_token_are_ignored_as_in_node(api: TestClient) -> None:
    answer = register(api, about(), headers={"Authorization": f"Bearer {TOKEN} and more"})

    assert answer.status_code == 201


def test_without_a_token_there_is_no_publishing(
    mongodb_uri: str, network: FakeNetwork, bucket: FakeBucket
) -> None:
    with running(settings(mongodb_uri), network, None) as client:
        api = _with_bucket(client, bucket)
        answers = [register(api, about()), publish(api, new_version())]

    assert [(a.status_code, a.json()) for a in answers] == [(503, {"error": NOT_CONFIGURED})] * 2


def test_without_a_bucket_nothing_is_registered(
    mongodb_uri: str, network: FakeNetwork, db: Database[dict[str, Any]]
) -> None:
    body = about()
    with running(settings(mongodb_uri, release_token=SecretStr(TOKEN)), network, None) as client:
        answer = register(_with_bucket(client, None), body)

    assert (answer.status_code, answer.json()) == (503, {"error": NO_STORAGE})
    assert db["releases"].find_one({"version": body["version"]}) is None


# Publishing


def test_publishing_an_unknown_version_is_404(api: TestClient) -> None:
    answer = publish(api, new_version())

    assert (answer.status_code, answer.json()) == (404, {"error": NO_SUCH_RELEASE})


def test_publishing_before_the_upload_is_409(api: TestClient) -> None:
    body = about()
    register(api, body)

    answer = publish(api, body["version"])

    assert (answer.status_code, answer.json()) == (409, {"error": NOT_UPLOADED})


def test_a_bundle_of_another_size_is_not_published(api: TestClient, bucket: FakeBucket) -> None:
    body = about(size=2048)
    register(api, body)
    bucket.uploaded[body["version"]] = 2049

    answer = publish(api, body["version"])

    assert (answer.status_code, answer.json()) == (409, {"error": "Uploaded 2049 bytes, expected 2048"})
    assert latest_version(api) != body["version"]


def test_a_release_registered_again_while_publishing_is_not_published(
    api: TestClient, mongodb_uri: str, db: Database[dict[str, Any]]
) -> None:
    """Publishing writes what it checked, or nothing (the route answers CHANGED)."""
    first = about()
    register(api, first)

    async def publish_the_first_after_a_second_registration() -> object:
        client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongodb_uri, tz_aware=True)
        releases = Releases(client.get_default_database())
        checked = await releases.find(first["version"])
        await releases.register(version=first["version"], notes="", size=4096, sha256="0" * 64)
        assert checked is not None
        outcome = await releases.publish(checked)
        await client.close()
        return outcome

    assert asyncio.run(publish_the_first_after_a_second_registration()) is None
    assert stored(db, first["version"])["status"] == "uploading"


# Rolling the fleet back (quirk 10)


def test_publishing_an_older_version_again_makes_it_the_latest(api: TestClient, bucket: FakeBucket) -> None:
    older = published(api, bucket)
    newer = published(api, bucket)
    assert latest_version(api) == newer["version"]

    again = publish(api, older["version"])

    assert again.status_code == 200
    assert again.json()["release"]["publishedAt"] > older["publishedAt"]
    assert latest_version(api) == older["version"]


def test_the_script_run_again_for_a_published_version_rolls_back_to_it(
    api: TestClient, bucket: FakeBucket, db: Database[dict[str, Any]]
) -> None:
    """Register with the same bundle (a grant, 200), upload, publish."""
    body = about(notes="Faster live view")
    published(api, bucket, body)
    published(api, bucket)

    again = register(api, {**body, "notes": "Different words"})

    assert again.status_code == 200
    assert again.json()["url"].startswith("https://bucket.example/")
    assert stored(db, body["version"])["status"] == "published"
    assert stored(db, body["version"])["notes"] == "Faster live view"
    assert publish(api, body["version"]).status_code == 200
    assert latest_version(api) == body["version"]


def test_a_published_version_is_never_replaced_by_another_bundle(
    api: TestClient, bucket: FakeBucket, db: Database[dict[str, Any]]
) -> None:
    body = about()
    published(api, bucket, body)

    answer = register(api, about(body["version"]))

    assert (answer.status_code, answer.json()) == (409, {"error": f"{body['version']} is already published"})
    assert stored(db, body["version"])["sha256"] == body["sha256"]


def test_publishing_again_checks_the_bucket_again(api: TestClient, bucket: FakeBucket) -> None:
    older = published(api, bucket)
    newer = published(api, bucket)
    del bucket.uploaded[older["version"]]

    answer = publish(api, older["version"])

    assert (answer.status_code, answer.json()) == (409, {"error": NOT_UPLOADED})
    assert latest_version(api) == newer["version"]
