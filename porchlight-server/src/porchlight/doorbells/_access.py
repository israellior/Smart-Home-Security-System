"""Who may touch a doorbell: one of its people (Node's requireDeviceAccess),
its owner (requireDeviceOwner), or the doorbell itself, by the credential it
was built with (requireDevice). FastAPI dependencies, so a route that names
one can't forget the check.
"""

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from bson import ObjectId
from fastapi import Depends, Header, HTTPException

from porchlight.accounts import SignedIn
from porchlight.doorbells._doorbells import Doorbell, Doorbells, Memberships
from porchlight.shared.database import now
from porchlight.shared.resources import Document, Resources, resources

log = logging.getLogger(__name__)

NOT_FOUND = "Device not found"
ONLY_OWNER = "Only the doorbell owner can do that"
MISSING = "Missing or malformed Authorization header"
INVALID_CREDENTIAL = "Invalid device credential"
NOT_THIS_DOORBELL = "Credential does not match the device in the path"

CONTACT_EVERY = timedelta(minutes=1)
"""How often a doorbell's lastContactAt is written, at most. A doorbell that's
awake calls constantly, and a minute is far finer than "is it online?" needs."""

CREDENTIAL_PREFIX = "pl"
DEVICE_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,31}")
"""A doorbell's name: lower case, so it can't hold the credential's underscore."""


@dataclass(frozen=True)
class Member:
    """One of a doorbell's people, calling about it."""

    doorbell: Doorbell
    user_id: ObjectId
    role: str
    """"owner" or "member"."""


def _doorbell_id(device: str) -> ObjectId:
    if not ObjectId.is_valid(device):
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return ObjectId(device)


async def member(device: str, caller: SignedIn, r: Annotated[Resources, Depends(resources)]) -> Member:
    """The doorbell in the path, if the caller belongs to it. The same 404 for
    an id that can't be one, a doorbell that isn't there and one that isn't
    theirs, so nobody can find out which doorbells exist."""
    doorbell_id = _doorbell_id(device)
    role = await Memberships(r.db).role(doorbell_id, caller.user_id)
    if role is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    doorbell = await Doorbells(r.db).find(doorbell_id)
    if doorbell is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return Member(doorbell=doorbell, user_id=caller.user_id, role=role)


async def calling_doorbell(
    r: Annotated[Resources, Depends(resources)], authorization: Annotated[str, Header()] = ""
) -> Doorbell:
    """The doorbell whose credential this is: "Authorization: Bearer
    pl_<deviceId>_<secret>", as minted at the factory. One answer for a
    malformed credential, an unknown doorbell and a wrong secret, so the
    answer doesn't say which doorbells are real. A database error is a 500,
    never a 401: a doorbell drops what it was sending on a 401, and retries
    on a 500."""
    return await _credentialed(r, authorization, in_path=None)


async def doorbell_in_path(
    device_id: str, r: Annotated[Resources, Depends(resources)], authorization: Annotated[str, Header()] = ""
) -> Doorbell:
    """As `calling_doorbell`, for a route under /api/devices/{device_id}/:
    the path and the credential both name a doorbell, and must agree (403),
    or porch-1 could ask for porch-2's certificate with its own perfectly
    good credential. Checked after the credential, as Node checks it."""
    return await _credentialed(r, authorization, in_path=device_id)


async def _credentialed(r: Resources, authorization: str, *, in_path: str | None) -> Doorbell:
    # Node's split(" "): the second word is the credential, and any more are ignored.
    words = authorization.split(" ")
    scheme, credential = words[0], words[1] if len(words) > 1 else ""
    if scheme != "Bearer" or not credential:
        raise HTTPException(status_code=401, detail=MISSING)

    parsed = parse_credential(credential)
    if parsed is None:
        raise HTTPException(status_code=401, detail=INVALID_CREDENTIAL)
    device_id, secret = parsed
    doorbells = Doorbells(r.db)
    found = await doorbells.by_device_id(device_id)
    if found is None or not secret_matches(secret, found.credential_hash):
        raise HTTPException(status_code=401, detail=INVALID_CREDENTIAL)
    if in_path is not None and in_path != device_id:
        raise HTTPException(status_code=403, detail=NOT_THIS_DOORBELL)

    at = now()
    if found.last_contact_at is None or at - found.last_contact_at >= CONTACT_EVERY:
        # Noting the call is not a reason to fail what the doorbell asked for.
        try:
            await doorbells.contacted(found.doorbell.id, at)
        except Exception as error:  # logged; the request goes on, as in Node
            log.warning("Could not note contact from %s: %s", device_id, error)
    return found.doorbell


def parse_credential(raw: str) -> tuple[str, str] | None:
    """The doorbell's name and its secret, or None. Split at the first two
    underscores only: the secret is base64url, which has underscores of its
    own, and the prefix and the name can't."""
    prefix, sep, rest = raw.partition("_")
    if not sep or not prefix:
        return None
    device_id, sep, secret = rest.partition("_")
    if not sep or not device_id:
        return None
    if prefix != CREDENTIAL_PREFIX or not secret or not DEVICE_ID.fullmatch(device_id):
        return None
    return device_id, secret


def secret_matches(secret: str, stored_hash: str | None) -> bool:
    """SHA-256, compared in constant time. SHA-256 rather than a slow hash
    because the secret is 32 random bytes, not a password someone chose."""
    if not stored_hash:
        return False
    return hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest().encode(), stored_hash.encode())


MemberOf = Annotated[Member, Depends(member)]
"""For a route under /api/devices/{device}/...: `caller: MemberOf`."""


async def owner(caller: MemberOf) -> Member:
    """The doorbell in the path, if the caller is its owner. Belonging comes
    first, so a stranger still gets the 404, never this 403."""
    if caller.role != "owner":
        raise HTTPException(status_code=403, detail=ONLY_OWNER)
    return caller


OwnerOf = Annotated[Member, Depends(owner)]
"""For a route only a doorbell's owner may use: `caller: OwnerOf`."""

CallingDoorbell = Annotated[Doorbell, Depends(calling_doorbell)]
"""For a route the doorbell calls: `doorbell: CallingDoorbell`."""

DoorbellInPath = Annotated[Doorbell, Depends(doorbell_in_path)]
"""For a route the doorbell calls under its own name: `doorbell: DoorbellInPath`."""


@dataclass(frozen=True)
class Belonging:
    """One of a doorbell's people calling about it, with both whole documents,
    for the routes that show the doorbell or change it (the same two reads as
    `member`, without leaving fields out)."""

    device: Document
    membership: Document
    user_id: ObjectId

    @property
    def doorbell_id(self) -> ObjectId:
        return self.device["_id"]

    @property
    def is_owner(self) -> bool:
        return self.membership.get("role", "member") == "owner"


async def belonging(device: str, caller: SignedIn, r: Annotated[Resources, Depends(resources)]) -> Belonging:
    """As `member`: the same checks, in the same order, with the same 404."""
    doorbell_id = _doorbell_id(device)
    membership = await Memberships(r.db).get(doorbell_id, caller.user_id)
    if membership is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    document = await Doorbells(r.db).document(doorbell_id)
    if document is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return Belonging(device=document, membership=membership, user_id=caller.user_id)


BelongsTo = Annotated[Belonging, Depends(belonging)]
"""For a route that shows or changes the doorbell: `caller: BelongsTo`."""


async def owning(caller: BelongsTo) -> Belonging:
    """As `owner`, for the routes that take BelongsTo."""
    if not caller.is_owner:
        raise HTTPException(status_code=403, detail=ONLY_OWNER)
    return caller


OwnsIt = Annotated[Belonging, Depends(owning)]
"""For a route only the owner may use that shows the doorbell: `caller: OwnsIt`."""
