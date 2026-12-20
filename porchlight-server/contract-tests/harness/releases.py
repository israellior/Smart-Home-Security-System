"""Releases made the way the build machine's publish script makes them:
register with the release token, upload the bundle with the grant, publish.

Only ever against a bench. A release published on a real server is offered to
every doorbell on it (see `bench.RELEASE_TOKEN`).
"""

import hashlib
import secrets
from dataclasses import dataclass, field

import httpx

from harness import bench
from harness.api import Caller, api, expect
from harness.clips import put
from harness.doorbells import random_id

RELEASES = "/api/releases"


@dataclass(frozen=True)
class Token:
    """A bare bearer token, as the publish script sends it."""

    authorization: str = field(repr=False)


def build_machine() -> Token | None:
    """The publish script's token for the server under test, if there is one."""
    return Token(f"Bearer {bench.RELEASE_TOKEN}") if bench.RELEASE_TOKEN else None


def new_version() -> str:
    return f"ct-{random_id(10)}"


def bundle(size: int = 2048) -> bytes:
    return secrets.token_bytes(size)


def about(
    data: bytes, version: str | None = None, notes: str | None = "Clearer Wi-Fi signal in the app"
) -> dict:
    """What the publish script sends: the version, the notes, and the bundle's size and SHA-256."""
    body = {
        "version": version or new_version(),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if notes is not None:
        body["notes"] = notes
    return body


def register(caller: Caller | None, body: dict) -> httpx.Response:
    """Step 1."""
    return api(caller).post(RELEASES, json=body)


def publish(caller: Caller | None, version: str) -> httpx.Response:
    """Step 3."""
    return api(caller).post(f"{RELEASES}/{version}/publish")


def uploaded(build_machine: Token, data: bytes, **about_it) -> dict:
    """Steps 1 and 2: registered, and the bundle in the bucket."""
    body = about(data, **about_it)
    grant = expect(register(build_machine, body), 201)
    assert put(grant, data) == 200
    return body


def published(build_machine: Token, **about_it) -> dict:
    """All three steps. The release as the server answers it."""
    body = uploaded(build_machine, bundle(), **about_it)
    return expect(publish(build_machine, body["version"]), 200)["release"]
