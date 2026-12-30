"""Accounts: who a person is to Porchlight. Their profile, deleting the
account, and signing out everywhere (Node's /api/auth). Signing in is
Cognito's job; checking who's calling is this module's, for every module.

The sign-in check is here from the first module that moved (Notifications).
The person's own page (who they are, their name) moved in module 7
(2026-12-28, _me_routes.py). Deleting the account and signing out
everywhere moved with it, but their routes are the removals package's,
since both reach into other modules; what they need of the person and of
Cognito is here (`identities_of`, `sign_out_everywhere`, `delete_person`,
`cognito_admin`).

Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from collections.abc import Sequence

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.accounts._cognito_admin import CognitoAdmin, cognito_admin
from porchlight.accounts._me_routes import router
from porchlight.accounts._people import Contact, People
from porchlight.accounts._signin import Caller, SignedIn, current_user, signed_in
from porchlight.shared.resources import Document, Resources


async def start(r: Resources) -> None:
    """Run once when the api starts: the people's indexes, as Node's
    Mongoose made them, so a new database has them too."""
    await People(r.db).prepare()


async def name_of(db: AsyncDatabase[Document], user_id: ObjectId) -> str | None:
    """What a person is called, as others are shown it (who saved a clip)."""
    return await People(db).name(user_id)


async def still_here(db: AsyncDatabase[Document], user_ids: Sequence[ObjectId]) -> set[ObjectId]:
    """Which of these people still have an account."""
    return await People(db).existing(user_ids)


async def contacts(db: AsyncDatabase[Document], user_ids: Sequence[ObjectId]) -> dict[ObjectId, Contact]:
    """These people's names and emails, as a doorbell's members list shows
    them. People who are gone aren't there."""
    return await People(db).contacts(user_ids)


async def identities_of(db: AsyncDatabase[Document], user_id: ObjectId) -> list[str] | None:
    """A person's identities at Cognito (their usernames there), or None if
    they have no account here."""
    return await People(db).identities(user_id)


async def sign_out_everywhere(db: AsyncDatabase[Document], user_id: ObjectId) -> list[str] | None:
    """Ends every session of theirs here, now: a token from a sign-in before
    this is refused. Their Cognito usernames, or None if they aren't here."""
    return await People(db).sign_out_everywhere(user_id)


async def delete_person(db: AsyncDatabase[Document], user_id: ObjectId) -> None:
    """The person themselves, last of all when an account is deleted."""
    await People(db).delete(user_id)


__all__ = [
    "Caller",
    "CognitoAdmin",
    "Contact",
    "SignedIn",
    "cognito_admin",
    "contacts",
    "current_user",
    "delete_person",
    "identities_of",
    "name_of",
    "router",
    "sign_out_everywhere",
    "signed_in",
    "start",
    "still_here",
]
