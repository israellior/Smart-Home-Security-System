"""Making a doorbell's identity: the factory (Node's scripts/mint-device.mjs).
The only place a doorbell's credential is ever made. What the hardware is
born knowing (its birth certificate) is the factory command's to print
(porchlight/factory.py); this file makes the doorbell's record to match.

A credential is `pl_<device id>_<secret>`, the secret 32 random bytes in
base64url, stored only as its SHA-256 (_access.py checks it). A claim code is
stored only as its HMAC under the server's key (_codes.py). The setup Wi-Fi's
name and password are on the certificate and the label but never stored: they
matter only before the doorbell has a network, and a database without them
can't leak them.
"""

import base64
import hashlib
import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from porchlight.doorbells._access import CREDENTIAL_PREFIX, DEVICE_ID
from porchlight.doorbells._certificates import Identities
from porchlight.doorbells._codes import ALPHABET, claim_hash
from porchlight.doorbells._doorbells import DEFAULTS, Doorbells
from porchlight.shared.database import now
from porchlight.shared.resources import Document

log = logging.getLogger(__name__)

SECRET_BYTES = 32
CLAIM_CODE_LENGTH = 6
SETUP_SSID_PREFIX = "Porchlight-"
SETUP_SSID_SUFFIX = 4
SETUP_PASSWORD_LENGTH = 12
CLAIM_CODE_TRIES = 5
"""A random code can collide with one already out; the unique index is the
guarantee, and a collision only means drawing again."""


class MintRefused(Exception):
    """Something about the request means nothing should be minted. The
    message says what, in the operator's words; nothing was written."""


def device_id_of(raw: str | None) -> str:
    """What was typed as a device id, as it's stored: trimmed, lower case."""
    return (raw or "").strip().lower()


def is_device_id(value: str) -> bool:
    """2 to 32 lower-case letters, digits and hyphens, starting with a letter or digit."""
    return DEVICE_ID.fullmatch(value) is not None


def new_credential(device_id: str) -> tuple[str, str]:
    """The credential and the hash that's stored of it."""
    secret = base64.urlsafe_b64encode(secrets.token_bytes(SECRET_BYTES)).rstrip(b"=").decode()
    return f"{CREDENTIAL_PREFIX}_{device_id}_{secret}", hashlib.sha256(secret.encode()).hexdigest()


def _draw(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def new_claim_code() -> str:
    """Six of the label alphabet's characters."""
    return _draw(CLAIM_CODE_LENGTH)


def new_setup_ap() -> tuple[str, str]:
    """The setup Wi-Fi's name and password, drawn once per doorbell: the
    label and the certificate must say the same."""
    return SETUP_SSID_PREFIX + _draw(SETUP_SSID_SUFFIX), _draw(SETUP_PASSWORD_LENGTH)


@dataclass(frozen=True)
class Minted:
    """One doorbell minted: its record as stored, and the secrets shown once."""

    doorbell: Document
    credential: str
    claim_code: str | None
    """None for a doorbell that's claimed already: a second live way to own it would be a hole."""
    setup_ssid: str
    setup_password: str
    replacing: bool
    """A re-mint: the old credential stopped working when this was saved."""
    retired: int = 0
    """The old credential's IoT Core certificates retired."""
    retire_failed: str | None = None
    """Why they couldn't be, when they couldn't: they still connect."""


class Factory:
    """The factory's side of the doorbells: a Facade (GoF) over the records,
    the memberships and IoT Core, so the command sees "mint porch-3" and not
    documents and certificates."""

    def __init__(self, db: AsyncDatabase[Document], identities: Identities, *, key: str) -> None:
        self._db = db
        self._devices = db["devices"]
        self._memberships = db["memberships"]
        self._users = db["users"]
        self._identities = identities
        self._key = key

    async def prepare(self) -> None:
        """The doorbells' unique indexes, as the api makes them when it starts:
        they keep two doorbells off one device id or one claim code. Made here
        too, as Mongoose made them for Node's script, so a run before any api
        has started is as safe as one after."""
        await Doorbells(self._db).prepare()

    async def mint(
        self,
        device_id: str,
        *,
        record: str | None = None,
        name: str | None = None,
        location: str | None = None,
        force: bool = False,
        reclaim: bool = False,
    ) -> Minted:
        """Mints one doorbell. `record` is an existing doorbell's id, made in
        the app, for the hardware to become (its people stay). `force`
        replaces a credential; `reclaim` lets a doorbell nobody owns be
        claimed again. Which record it is, is settled before anything is
        made: a credential printed for a doorbell that then isn't saved is a
        secret loose in a terminal for nothing."""
        existing = await self._which(device_id, record, force=force)
        if (
            reclaim
            and existing is not None
            and await self._memberships.find_one({"device": existing["_id"], "role": "owner"})
        ):
            raise MintRefused(
                f"{existing.get('name', DEFAULTS['name'])} still has an owner. Releasing a doorbell is the "
                "owner's action - have them delete it in the app, or remove the owner membership first."
            )

        credential, credential_hash = new_credential(device_id)
        replacing = existing is not None and bool(existing.get("credentialHash"))
        at = now()
        changes: Document = {"deviceId": device_id, "credentialHash": credential_hash, "provisionedAt": at}
        if name:
            changes["name"] = name
        if location:
            changes["location"] = location
        if reclaim:
            changes["claimedAt"] = None
        claimed = existing is not None and existing.get("claimedAt") is not None and not reclaim

        claim_code: str | None = None
        doorbell: Document | None = None
        for _ in range(1 if claimed else CLAIM_CODE_TRIES):
            if not claimed:
                claim_code = new_claim_code()
                changes["claimCodeHash"] = claim_hash(self._key, claim_code)
            try:
                doorbell = await self._save(existing, changes, at)
                break
            except DuplicateKeyError as error:
                taken = (error.details or {}).get("keyPattern", {})
                if "deviceId" in taken:
                    raise MintRefused(f'Another doorbell is already provisioned as "{device_id}".') from error
                if "claimCodeHash" not in taken or claimed:
                    raise
        if doorbell is None:
            raise MintRefused("No free claim code after five draws; run it again.")

        ssid, password = new_setup_ap()
        minted = Minted(
            doorbell=doorbell,
            credential=credential,
            claim_code=None if claimed else claim_code,
            setup_ssid=ssid,
            setup_password=password,
            replacing=replacing,
        )
        if not replacing:
            return minted
        # A re-mint is a revocation: the certificate the old credential was
        # exchanged for goes too. The thing stays; the re-flashed doorbell
        # asks for a new certificate with its new credential.
        try:
            retired = await self._identities.retire_all(device_id, keep_thing=True)
        except Exception as error:  # said to the operator; the mint stands
            return replace(minted, retire_failed=str(error) or type(error).__name__)
        return replace(minted, retired=retired)

    async def _which(self, device_id: str, record: str | None, *, force: bool) -> Document | None:
        if record is not None:
            if not ObjectId.is_valid(record):
                raise MintRefused(f'--attach needs a device id; "{record}" is not one.')
            found = await self._devices.find_one({"_id": ObjectId(record)})
            if found is None:
                raise MintRefused(f"No doorbell with id {record}.")
            if found.get("credentialHash") and not force:
                raise MintRefused(
                    f"{found.get('name', DEFAULTS['name'])} already has hardware provisioned. "
                    "Re-run with --force to replace it."
                )
            return found
        found = await self._devices.find_one({"deviceId": device_id})
        if found is not None and not force:
            raise MintRefused(
                f'"{device_id}" is already provisioned. Re-run with --force to replace its credential.'
            )
        return found

    async def _save(self, existing: Document | None, changes: Document, at: datetime) -> Document:
        """Writes the doorbell as Mongoose's save does: a new one whole, with
        every default; an existing one only what changed, and updatedAt."""
        if existing is None:
            document: Document = {
                "_id": ObjectId(),
                **DEFAULTS,
                **changes,
                "createdAt": at,
                "updatedAt": at,
                "__v": 0,
            }
            await self._devices.insert_one(document)
            return document
        update = {**changes, "updatedAt": at}
        await self._devices.update_one({"_id": existing["_id"]}, {"$set": update})
        return {**existing, **update}

    async def taken(self, device_ids: Sequence[str]) -> list[str]:
        """Which of these are provisioned already."""
        found = self._devices.find({"deviceId": {"$in": list(device_ids)}}, {"deviceId": 1})
        return [document["deviceId"] async for document in found]

    async def next_in_series(self, prefix: str) -> int:
        """The next free number after `prefix-`: a production run is one
        batch after another, and nobody should have to remember where the
        last one stopped. `prefix` must be a device id (it goes in a pattern,
        and a device id holds nothing a pattern reads specially)."""
        pattern = re.compile(f"^{re.escape(prefix)}-\\d+$")
        highest = 0
        async for document in self._devices.find({"deviceId": {"$regex": pattern.pattern}}, {"deviceId": 1}):
            number = document["deviceId"][len(prefix) + 1 :]
            if number.isdigit():
                highest = max(highest, int(number))
        return highest + 1

    async def owner_email(self, doorbell_id: ObjectId) -> str | None:
        """Who owns it, by email, for the operator; None when nobody does."""
        owner = await self._memberships.find_one({"device": doorbell_id, "role": "owner"})
        if owner is None:
            return None
        person = await self._users.find_one({"_id": owner["user"]}, {"email": 1})
        return str(person.get("email") or owner["user"]) if person else str(owner["user"])
