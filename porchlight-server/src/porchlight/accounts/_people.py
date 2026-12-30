"""Who a Cognito identity is, among the people in `users`, as Node's
services/identity.js decides it.

A known identity is a lookup. The first time an identity is seen, it's
linked by its verified email to the person who already has that email, or
becomes a new person. The same person signing in with Google and with a
password is two identities, both linked to one person.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import httpx2
from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from porchlight.accounts._tokens import AccessToken
from porchlight.shared.database import ensure_index, now
from porchlight.shared.resources import Document

log = logging.getLogger(__name__)

NAME_MAX = 100


@dataclass(frozen=True)
class Person:
    id: ObjectId
    signed_out_at: datetime | None
    """"Sign out everywhere": a session that began before this is over."""


_FOR_AUTH = {"_id": 1, "signedOutAt": 1}
_PROFILE = {"name": 1, "email": 1}


def _usernames(document: Document) -> list[str]:
    """The Cognito usernames of a person's identities (one each: Google, a password)."""
    listed = document.get("cognito")
    identities = cast(list[Any], listed) if isinstance(listed, list) else []
    usernames: list[str] = []
    for identity in identities:
        username = cast(dict[str, Any], identity).get("username") if isinstance(identity, dict) else None
        if isinstance(username, str):
            usernames.append(username)
    return usernames


@dataclass(frozen=True)
class Contact:
    """How a person is shown to the others on a doorbell. None for one an
    old account lacks."""

    name: str | None
    email: str | None


def _person(document: Document) -> Person:
    return Person(id=document["_id"], signed_out_at=document.get("signedOutAt"))


class People:
    """A Repository over `users`: the rest of the module asks for people,
    and only this class knows they are documents. It writes them as Node's
    Mongoose did (models/User.js), so the people Node made and the people
    made since look alike."""

    def __init__(self, db: AsyncDatabase[Document]) -> None:
        self._users = db["users"]

    async def prepare(self) -> None:
        """Node's indexes, with Mongoose's names and options: one person per
        email and per Cognito identity. Only the database enforces either:
        two first sign-ins at once both try to add the person, and `add`
        relies on the loser being refused."""
        await ensure_index(self._users, [("email", 1)], name="email_1", unique=True)
        await ensure_index(self._users, [("cognito.sub", 1)], name="cognito.sub_1", unique=True, sparse=True)

    async def by_identity(self, sub: str) -> Person | None:
        found = await self._users.find_one({"cognito.sub": sub}, _FOR_AUTH)
        return _person(found) if found else None

    async def link(self, email: str, identity: dict[str, str]) -> Person | None:
        """Adds the identity to the person with this email, if there is one."""
        linked = await self._users.find_one_and_update(
            {"email": email},
            {"$addToSet": {"cognito": identity}, "$set": {"updatedAt": now()}},
            projection=_FOR_AUTH,
            return_document=ReturnDocument.AFTER,
        )
        return _person(linked) if linked else None

    async def add(self, name: str, email: str, identity: dict[str, str]) -> Person:
        """A new person. Raises DuplicateKeyError if the email or the identity was taken meanwhile."""
        at = now()
        added = await self._users.insert_one(
            {"name": name, "email": email, "cognito": [identity], "createdAt": at, "updatedAt": at, "__v": 0}
        )
        return Person(id=added.inserted_id, signed_out_at=None)

    async def name(self, user_id: ObjectId) -> str | None:
        """What they're called, or None if they have no name or aren't there."""
        found = await self._users.find_one({"_id": user_id}, {"name": 1})
        return found.get("name") if found else None

    async def contacts(self, user_ids: Sequence[ObjectId]) -> dict[ObjectId, Contact]:
        """These people's names and emails, by id; the ones who are gone aren't there."""
        if not user_ids:
            return {}
        found = self._users.find({"_id": {"$in": list(user_ids)}}, {"name": 1, "email": 1})
        return {
            document["_id"]: Contact(name=document.get("name"), email=document.get("email"))
            async for document in found
        }

    async def profile(self, user_id: ObjectId) -> Document | None:
        """Their name and email, as the person sees them on their own page."""
        return await self._users.find_one({"_id": user_id}, _PROFILE)

    async def rename(self, user_id: ObjectId, name: str) -> Document | None:
        """A new name (Node's findByIdAndUpdate, with Mongoose's updatedAt)."""
        return await self._users.find_one_and_update(
            {"_id": user_id},
            {"$set": {"name": name, "updatedAt": now()}},
            projection=_PROFILE,
            return_document=ReturnDocument.AFTER,
        )

    async def sign_out_everywhere(self, user_id: ObjectId) -> list[str] | None:
        """Every session that began before now is over (the sign-in check reads
        signedOutAt). Their identities' Cognito usernames, or None if they
        aren't here."""
        at = now()
        found = await self._users.find_one_and_update(
            {"_id": user_id},
            {"$set": {"signedOutAt": at, "updatedAt": at}},
            projection={"cognito": 1},
            return_document=ReturnDocument.AFTER,
        )
        return None if found is None else _usernames(found)

    async def identities(self, user_id: ObjectId) -> list[str] | None:
        """Their identities' Cognito usernames, or None if they aren't here."""
        found = await self._users.find_one({"_id": user_id}, {"cognito": 1})
        return None if found is None else _usernames(found)

    async def delete(self, user_id: ObjectId) -> None:
        await self._users.delete_one({"_id": user_id})

    async def existing(self, user_ids: Sequence[ObjectId]) -> set[ObjectId]:
        """Which of these people are still here."""
        if not user_ids:
            return set()
        found = self._users.find({"_id": {"$in": list(user_ids)}}, {"_id": 1})
        return {document["_id"] async for document in found}


class CognitoUsers:
    """An Adapter (GoF) over Cognito's GetUser call: what an access token's
    owner says about themselves, as a plain dict. GetUser is authorised by
    the access token itself, so it needs no AWS credentials."""

    def __init__(self, *, region: str, http: httpx2.AsyncClient) -> None:
        self._url = f"https://cognito-idp.{region}.amazonaws.com/"
        self._http = http

    async def attributes(self, access_token: str) -> dict[str, str] | None:
        """The token owner's attributes, or None if Cognito no longer knows them."""
        answer = await self._http.post(
            self._url,
            content=json.dumps({"AccessToken": access_token}).encode(),
            headers={
                "Content-Type": "application/x-amz-json-1.1",
                "X-Amz-Target": "AWSCognitoIdentityProviderService.GetUser",
            },
        )
        if answer.status_code == 400:
            kind = str(answer.json().get("__type", ""))
            if kind.endswith(("NotAuthorizedException", "UserNotFoundException")):
                return None
        answer.raise_for_status()
        listed: list[dict[str, Any]] = answer.json().get("UserAttributes", [])
        return {str(item["Name"]): str(item["Value"]) for item in listed}


async def identify(
    token: AccessToken, raw_token: str, people: People, cognito: CognitoUsers
) -> Person | None:
    """The person this token's identity belongs to, linking or adding them on
    first sight. None when the identity has no verified email."""
    known = await people.by_identity(token.sub)
    if known:
        return known

    attributes = await cognito.attributes(raw_token)
    if attributes is None:
        return None
    email = attributes.get("email", "").strip().lower()
    if not email or attributes.get("email_verified") != "true":
        return None

    identity = {"sub": token.sub, "username": token.username}
    # Two requests from one new identity can race. The unique indexes on
    # `email` and `cognito.sub` let only one win; the loser finds the winner.
    for _ in range(2):
        try:
            linked = await people.link(email, identity)
            if linked:
                log.info("Identity %s linked to user %s", token.username, linked.id)
                return linked
            name = (attributes.get("name") or email.split("@")[0]).strip()[:NAME_MAX].strip() or "Someone"
            added = await people.add(name, email, identity)
            log.info("Identity %s is new user %s", token.username, added.id)
            return added
        except DuplicateKeyError:
            raced = await people.by_identity(token.sub)
            if raced:
                return raced
    raise RuntimeError(f"Could not link identity {token.username}")
