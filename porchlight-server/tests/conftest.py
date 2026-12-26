"""What the tests share: a database of the run's own, a fake network for
calls out, push keys, and the api with a caller who is already signed in.

The database is a real MongoDB, because what matters most is that the
documents written here look exactly like the ones Node's Mongoose writes.
On a laptop that's the bench's (contract-tests/bench, port 27117); in CI a
service container (PORCHLIGHT_TEST_MONGODB_URI). Nothing ever reaches a real
push service or Cognito: every call out goes to FakeNetwork (helpers.py).
"""

import os
import secrets
from collections.abc import Iterator
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from porchlight.events._routes import bucket as clip_bucket
from tests.helpers import (
    FakeNetwork,
    HeardNews,
    KeyPair,
    MemoryBucket,
    SignedInAs,
    new_key_pair,
    running,
    settings,
)

MONGODB = os.environ.get("PORCHLIGHT_TEST_MONGODB_URI", "mongodb://127.0.0.1:27117")
REQUIRE_MONGODB = os.environ.get("PORCHLIGHT_TEST_REQUIRE_MONGODB") == "1"
"""CI sets this, so a broken database fails the run instead of skipping half of it."""


@pytest.fixture(scope="session")
def mongodb_uri() -> Iterator[str]:
    """A database of the run's own, dropped at the end."""
    client: MongoClient[dict[str, Any]] = MongoClient(MONGODB, serverSelectionTimeoutMS=2000)
    try:
        client.admin.command("ping")
    except PyMongoError:
        client.close()
        if REQUIRE_MONGODB:
            raise
        pytest.skip(
            f"needs a MongoDB at {MONGODB}: start the bench (contract-tests/bench) "
            "or set PORCHLIGHT_TEST_MONGODB_URI"
        )
    name = f"porchlight_test_{secrets.token_hex(4)}"
    yield f"{MONGODB}/{name}"
    client.drop_database(name)
    client.close()


@pytest.fixture
def db(mongodb_uri: str) -> Iterator[Database[dict[str, Any]]]:
    """The same database, for looking at what the api wrote."""
    client: MongoClient[dict[str, Any]] = MongoClient(mongodb_uri, tz_aware=True)
    yield client.get_default_database()
    client.close()


@pytest.fixture
def network() -> FakeNetwork:
    return FakeNetwork()


@pytest.fixture
def vapid() -> KeyPair:
    return new_key_pair()


@pytest.fixture
def signed_in() -> SignedInAs:
    return SignedInAs()


@pytest.fixture
def api(
    mongodb_uri: str, network: FakeNetwork, vapid: KeyPair, signed_in: SignedInAs
) -> Iterator[TestClient]:
    """The api with push keys, and a caller who is signed in."""
    app_settings = settings(
        mongodb_uri, vapid_public_key=vapid.public_b64, vapid_private_key=SecretStr(vapid.private_b64)
    )
    with running(app_settings, network, signed_in) as client:
        yield client


@pytest.fixture
def news() -> HeardNews:
    return HeardNews()


@pytest.fixture
def bucket() -> MemoryBucket:
    return MemoryBucket()


@pytest.fixture
def events_api(
    mongodb_uri: str,
    network: FakeNetwork,
    vapid: KeyPair,
    signed_in: SignedInAs,
    news: HeardNews,
    bucket: MemoryBucket,
) -> Iterator[TestClient]:
    """The api as `api` has it, with live news heard in memory and the clips'
    bucket in memory."""
    app_settings = settings(
        mongodb_uri, vapid_public_key=vapid.public_b64, vapid_private_key=SecretStr(vapid.private_b64)
    )
    with running(app_settings, network, signed_in, news=news) as client:
        cast(FastAPI, client.app).dependency_overrides[clip_bucket] = lambda: bucket
        yield client
