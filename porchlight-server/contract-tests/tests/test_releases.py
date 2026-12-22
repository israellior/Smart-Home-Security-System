"""/api/releases: the software the doorbells are brought to.

The app asks for the latest release, to say whether a doorbell is behind and
what is new in it; it reads the version and the notes. The build machine's
publish script (`image/buildroot/publish-release.sh` in the device repo)
registers a release with the server's release token, uploads the signed
bundle straight to the bucket with the grant it gets back, and publishes it.
The newest published release is the one every doorbell is offered between 3
and 4 at night. The script gives up on any answer that is not 2xx, and reads
only the grant's `url`.

Publishing here happens only on a bench, because a release published on a
real server is offered to every doorbell on it. The token comes from the
bench's own settings, which a real server refuses (see `bench.RELEASE_TOKEN`).

Not tested: a server never given a token answers 503 to publishing, so it has
no publish endpoint rather than an open one (the bench has a token). And
`{"release": null}` before anything is published, which only a fresh bench
shows.

Rolling the fleet back (quirk 10): the script and Node's model say publishing
an older version again does it, and in Node it doesn't (registering again is a
409, publishing again changes nothing). The new server does it, and those
tests run where PORCHLIGHT_ROLLBACK is true; Node's answer isn't pinned.
"""

import pytest

from harness import bench
from harness.api import api, expect, expect_error
from harness.clips import put
from harness.people import Person
from harness.releases import (
    Token,
    about,
    bundle,
    new_version,
    publish,
    published,
    register,
    uploaded,
)

LATEST = "/api/releases/latest"

MAX_VERSION = 64
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
MAX_NOTES = 2000


@pytest.fixture(scope="module")
def person(people):
    return people.sign_up()


def latest(person: Person) -> dict | None:
    return expect(api(person).get(LATEST), 200)["release"]


def latest_version(person: Person) -> str | None:
    release = latest(person)
    return release and release["version"]


# What the app asks


def test_the_latest_release_needs_a_sign_in():
    expect(api().get(LATEST), 401)


def test_the_latest_is_the_newest_published(build_machine, person):
    published(build_machine)
    newest = published(build_machine, notes="Faster live view")

    shown = latest(person)

    assert (shown["version"], shown["notes"]) == (newest["version"], "Faster live view")


def test_a_release_not_yet_published_is_not_offered(build_machine, person):
    current = published(build_machine)

    uploaded(build_machine, bundle())

    assert latest_version(person) == current["version"]


def test_notes_are_trimmed(build_machine, person):
    release = published(build_machine, notes="  Clearer Wi-Fi signal\n")

    assert release["notes"] == "Clearer Wi-Fi signal"
    assert latest(person)["notes"] == "Clearer Wi-Fi signal"


def test_notes_may_be_left_out(build_machine, person):
    """The app shows no "What's new" then."""
    published(build_machine, notes=None)

    assert latest(person)["notes"] == ""


# Who may publish


@pytest.mark.parametrize("who", ["nobody", "a-person", "a-wrong-token", "the-token-not-as-bearer"])
def test_only_the_release_token_may_publish(build_machine, person, who):
    """A person's own sign-in is not enough: publishing is the last step of a
    build, not something done in the app."""
    caller = {
        "nobody": None,
        "a-person": person,
        "a-wrong-token": Token("Bearer not-the-release-token"),
        "the-token-not-as-bearer": Token(build_machine.authorization.replace("Bearer", "Basic", 1)),
    }[who]
    refused = about(bundle())
    ready = uploaded(build_machine, bundle())

    expect_error(register(caller, refused), 401)
    expect_error(publish(caller, ready["version"]), 401)

    expect_error(publish(build_machine, refused["version"]), 404)
    assert latest_version(person) != ready["version"]


# Registering a release


def test_registering_answers_with_a_grant_for_the_bundle(build_machine):
    data = bundle()

    grant = expect(register(build_machine, about(data)), 201)

    assert (grant["method"], grant["headers"]) == ("PUT", {"Content-Type": "application/octet-stream"})
    assert put(grant, data) == 200


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("version", ""),
        ("version", ".starts-with-a-dot"),
        ("version", "has/a/slash"),
        ("version", "has a space"),
        ("version", "x" * (MAX_VERSION + 1)),
        ("version", 14),
        ("version", None),
        ("bytes", 0),
        ("bytes", -1),
        ("bytes", 1.5),
        ("bytes", "2048"),
        ("bytes", MAX_BUNDLE_BYTES + 1),
        ("bytes", None),
        ("sha256", "A" * 64),
        ("sha256", "a" * 63),
        ("sha256", "g" * 64),
        ("sha256", None),
        ("notes", "n" * (MAX_NOTES + 1)),
        ("notes", 5),
    ],
    ids=[
        "version-empty",
        "version-dot-first",
        "version-slash",
        "version-space",
        "version-too-long",
        "version-a-number",
        "version-missing",
        "bytes-zero",
        "bytes-negative",
        "bytes-fraction",
        "bytes-as-text",
        "bytes-over-512-MiB",
        "bytes-missing",
        "sha256-uppercase",
        "sha256-short",
        "sha256-not-hex",
        "sha256-missing",
        "notes-too-long",
        "notes-a-number",
    ],
)
def test_a_release_must_be_described_properly(build_machine, name, value):
    """The version becomes part of the bundle's name in the bucket, and is
    what the doorbell reports back once it runs it."""
    body = about(bundle())
    if value is None:
        del body[name]
    else:
        body[name] = value

    expect_error(register(build_machine, body), 400)


@pytest.mark.parametrize("name", ["version", "bytes", "notes"])
def test_the_largest_accepted(build_machine, name):
    body = about(bundle())
    body[name] = {
        "version": new_version() + "-" + "x" * (MAX_VERSION - 14),
        "bytes": MAX_BUNDLE_BYTES,
        "notes": "n" * MAX_NOTES,
    }[name]

    expect(register(build_machine, body), 201)


def test_registering_again_before_publishing_replaces_it(build_machine, person):
    """How a failed upload is retried: the script runs again from the top."""
    version = new_version()
    uploaded(build_machine, bundle(1000), version=version, notes="First try")

    uploaded(build_machine, bundle(2000), version=version, notes="Second try")

    expect(publish(build_machine, version), 200)
    shown = latest(person)
    assert (shown["version"], shown["notes"]) == (version, "Second try")


def test_a_published_version_is_never_replaced(build_machine):
    """Doorbells may already be running what it describes."""
    release = published(build_machine)

    expect_error(register(build_machine, about(bundle(), version=release["version"])), 409)


# Publishing it


def test_publishing_answers_with_the_release(build_machine):
    body = uploaded(build_machine, bundle(), notes="Clearer Wi-Fi signal")

    release = expect(publish(build_machine, body["version"]), 200)["release"]

    assert (release["version"], release["notes"]) == (body["version"], "Clearer Wi-Fi signal")


def test_publishing_again_answers_the_same_release(build_machine):
    release = published(build_machine)

    again = expect(publish(build_machine, release["version"]), 200)["release"]

    assert again["version"] == release["version"]


def test_publishing_an_unknown_version_is_404(build_machine):
    expect_error(publish(build_machine, new_version()), 404)


def test_publishing_before_the_upload_is_409(build_machine, person):
    body = about(bundle())
    expect(register(build_machine, body), 201)

    expect_error(publish(build_machine, body["version"]), 409)
    assert latest_version(person) != body["version"]


def test_a_bundle_of_another_size_is_not_published(build_machine, person):
    """Checked against what the bucket holds. Registering again with a
    different size makes the mismatch the same way on S3 and on the bench."""
    data = bundle(500)
    body = uploaded(build_machine, data)
    expect(register(build_machine, about(data + b"!", version=body["version"])), 201)

    expect_error(publish(build_machine, body["version"]), 409)
    assert latest_version(person) != body["version"]


# Rolling the fleet back (quirk 10): the new server only

rolls_back = pytest.mark.skipif(not bench.ROLLBACK, reason="only on a server that rolls back (quirk 10)")


@rolls_back
def test_publishing_an_older_version_again_makes_it_the_latest(build_machine, person):
    older = published(build_machine)
    published(build_machine)

    expect(publish(build_machine, older["version"]), 200)

    assert latest_version(person) == older["version"]


@rolls_back
def test_the_script_run_again_for_a_published_version_rolls_back_to_it(build_machine, person):
    """What publish-release.sh does: register (the same bundle, so a grant),
    upload it again, publish."""
    data = bundle()
    body = uploaded(build_machine, data, notes="Faster live view")
    expect(publish(build_machine, body["version"]), 200)
    published(build_machine)

    grant = expect(register(build_machine, body), 200)
    assert put(grant, data) == 200
    expect(publish(build_machine, body["version"]), 200)

    shown = latest(person)
    assert (shown["version"], shown["notes"]) == (body["version"], "Faster live view")
