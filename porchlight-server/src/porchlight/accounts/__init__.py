"""Accounts: who a person is to Porchlight. Their profile, deleting the
account, and signing out everywhere (Node's /api/auth). Signing in is
Cognito's job; checking who's calling is this module's, for every module.

The sign-in check is here from the first module that moved (Notifications).
Accounts' own routes move later, after Doorbells, because deleting an
account purges the doorbells it owns. Other modules use only what this file
exports. The package's other files are private (named _like_this.py), and
`lint-imports` checks that.
"""

from collections.abc import Sequence

from bson import ObjectId
from fastapi import APIRouter
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.accounts._people import Contact, People
from porchlight.accounts._signin import Caller, SignedIn, current_user
from porchlight.shared.resources import Document

router = APIRouter()
"""This module's routes. Empty until it moves."""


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


__all__ = ["Caller", "Contact", "SignedIn", "contacts", "current_user", "name_of", "router", "still_here"]
