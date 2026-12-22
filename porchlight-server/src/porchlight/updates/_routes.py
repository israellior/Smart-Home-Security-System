"""/api/releases: the app asks for the latest release, and the build
machine's publish script registers a release, uploads its bundle with the
grant it gets back, and publishes it (image/buildroot/publish-release.sh in
the device repo). The script gives up on any answer that isn't 2xx, and
reads only the grant's `url`.

Node's answers, word for word (controllers/updateController.js), with one
difference, quirk 10: Node's model and the script both say publishing an
older version again rolls the fleet back, and in Node it doesn't (registering
it again is a 409, and publishing it again changes nothing). Here it does:
registering a published version again with the same bundle answers a grant,
and publishing it again makes it the newest. With another bundle it's still
a 409: a published version is never replaced.
"""

import hashlib
import hmac
import re
from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Response

from porchlight.accounts import SignedIn
from porchlight.shared.database import js_time, js_trim
from porchlight.shared.resources import Resources, resources
from porchlight.updates._bundles import Bundles, s3_bundles
from porchlight.updates._releases import Registered, Release, Releases

NOT_CONFIGURED = "Publishing is not configured on this server"
NOT_AUTHORISED = "Not authorised to publish"
NO_STORAGE = "Clip storage is not configured"
BAD_VERSION = "version must be letters, digits, dots, dashes or underscores"
BAD_SIZE = "`bytes` must be the bundle size"
BAD_SHA256 = "`sha256` must be 64 lowercase hex digits"
NO_SUCH_RELEASE = "No such release"
NOT_UPLOADED = "The bundle has not been uploaded"
CHANGED = "The release was registered again meanwhile. Publish it again."

MAX_BUNDLE_BYTES = 512 * 1024 * 1024
"""A bundle is ~90 MB today. Far above that is a mistake, not a release."""

MAX_NOTES = 2000
BAD_NOTES = f"notes must be text, at most {MAX_NOTES} characters"

VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
"""What make-bundle.sh writes into a manifest, and safe as one path segment in the bucket."""

SHA256 = re.compile(r"[0-9a-f]{64}")

router = APIRouter(prefix="/api/releases")

JsonBody = Annotated[Any, Body()]


def _s3_bundles(r: Resources) -> Bundles | None:
    return s3_bundles(r.settings)


def made_bundles(r: Resources) -> Bundles | None:
    """The bucket's bundles, made once per app (per_app keys on the function,
    so it must be the same one each time); None without a bucket."""
    return r.per_app(_s3_bundles)


async def bundles(r: Annotated[Resources, Depends(resources)]) -> Bundles | None:
    """For a route. Async, so it runs on the event loop and never in two
    threads at once; the client itself is made when the api starts."""
    return made_bundles(r)


async def build_machine(
    r: Annotated[Resources, Depends(resources)], authorization: Annotated[str, Header()] = ""
) -> None:
    """Who may publish: whoever holds RELEASE_TOKEN, which is the publish
    script on the build machine. A bearer secret rather than a person's role,
    because publishing is the last step of a build, not something done in
    the app. It can't put code on a doorbell: RAUC still wants the build
    machine's signature on the bundle."""
    expected = r.settings.release_token
    if expected is None:
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED)
    # Node's split(" "): the second word is the token, and any more are ignored.
    words = authorization.split(" ")
    scheme, token = words[0], words[1] if len(words) > 1 else ""
    # Compared as digests, so the comparison takes the same time whatever the
    # lengths, and doesn't tell the token's length either.
    if (
        scheme != "Bearer"
        or not token
        or not hmac.compare_digest(_digest(token), _digest(expected.get_secret_value()))
    ):
        raise HTTPException(status_code=401, detail=NOT_AUTHORISED)


BuildMachine = Annotated[None, Depends(build_machine)]
TheBundles = Annotated[Bundles | None, Depends(bundles)]


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _for_app(release: Release | None) -> dict[str, object] | None:
    if release is None:
        return None
    published_at = release.published_at and js_time(release.published_at)
    return {"version": release.version, "notes": release.notes, "publishedAt": published_at}


@router.get("/latest")
async def latest(caller: SignedIn, r: Annotated[Resources, Depends(resources)]) -> dict[str, object]:
    """For the app: what the doorbells are being brought to, and what's new in it."""
    return {"release": _for_app(await Releases(r.db).latest())}


@router.post("", status_code=201)
@router.post("/", status_code=201, include_in_schema=False)
async def register(
    _: BuildMachine,
    r: Annotated[Resources, Depends(resources)],
    store: TheBundles,
    response: Response,
    body: JsonBody = None,
) -> dict[str, object]:
    """Publishing, step 1: register the release and get somewhere to put it.
    Repeatable until it's published, so a failed upload is retried by running
    the script again."""
    if store is None:
        raise HTTPException(status_code=503, detail=NO_STORAGE)
    fields = cast(dict[str, Any], body) if isinstance(body, dict) else {}
    version, size, sha256, notes = _described(fields)

    registered = await Releases(r.db).register(
        version=version, notes=js_trim(notes), size=size, sha256=sha256
    )
    if registered is Registered.PUBLISHED:
        raise HTTPException(status_code=409, detail=f"{version} is already published")
    if registered is Registered.SAME_AS_PUBLISHED:
        # The script reads the grant and uploads the same bundle again, over
        # itself; then publishing makes it the newest.
        response.status_code = 200
    grant = await store.upload_grant(version, size)
    return {"url": grant.url, "method": grant.method, "headers": grant.headers}


def _described(fields: dict[str, Any]) -> tuple[str, int, str, str]:
    """The release as the script describes it, checked in Node's order."""
    version = fields.get("version")
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise HTTPException(status_code=400, detail=BAD_VERSION)
    size = _whole_number(fields.get("bytes"))
    if size is None or size <= 0 or size > MAX_BUNDLE_BYTES:
        raise HTTPException(status_code=400, detail=BAD_SIZE)
    sha256 = fields.get("sha256")
    if not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
        raise HTTPException(status_code=400, detail=BAD_SHA256)
    notes = fields.get("notes", "")
    # Counted as JavaScript counts a string's length: in UTF-16 units.
    if not isinstance(notes, str) or len(notes.encode("utf-16-le")) // 2 > MAX_NOTES:
        raise HTTPException(status_code=400, detail=BAD_NOTES)
    return version, size, sha256, notes


def _whole_number(value: object) -> int | None:
    """A JSON number that is whole, as JavaScript's Number.isInteger sees it:
    1000.0 is 1000, and true is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


@router.post("/{version}/publish")
async def publish(
    version: str, _: BuildMachine, r: Annotated[Resources, Depends(resources)], store: TheBundles
) -> dict[str, object]:
    """Step 3, after the upload: check the bucket has it, then make it the
    newest published release. Publishing a published version again makes it
    the newest again: how the fleet is rolled back to it."""
    releases = Releases(r.db)
    release = await releases.find(version)
    if release is None:
        raise HTTPException(status_code=404, detail=NO_SUCH_RELEASE)
    if store is None:
        raise HTTPException(status_code=503, detail=NO_STORAGE)

    uploaded = await store.size(release.version)
    if uploaded is None:
        raise HTTPException(status_code=409, detail=NOT_UPLOADED)
    if uploaded != release.size:
        raise HTTPException(status_code=409, detail=f"Uploaded {uploaded} bytes, expected {release.size}")

    published = await releases.publish(release)
    if published is None:
        raise HTTPException(status_code=409, detail=CHANGED)
    return {"release": _for_app(published)}
