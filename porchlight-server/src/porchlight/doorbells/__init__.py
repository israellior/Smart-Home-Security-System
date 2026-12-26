"""Doorbells: the doorbells a person has, and who shares them. Listing,
naming and preferences; claiming with a code; share codes and members;
Wi-Fi; the faces a doorbell knows. Also the doorbell's own calls: its
identity (/self) and its IoT certificate.

Moves from Node in step 4. Ahead of it, since Events (2026-12-25): the two
checks of who may touch a doorbell, one of its people or the doorbell itself
(Node's requireDeviceAccess and requireDevice), and who wants to hear about
it. Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from bson import ObjectId
from fastapi import APIRouter
from pymongo.asynchronous.database import AsyncDatabase

from porchlight.doorbells._access import CallingDoorbell, Member, MemberOf
from porchlight.doorbells._doorbells import Doorbell, Memberships
from porchlight.shared.resources import Document

router = APIRouter()
"""This module's routes. Empty until it moves."""


async def people_wanting(
    db: AsyncDatabase[Document], doorbell_id: ObjectId, preference: str
) -> list[ObjectId]:
    """The people on a doorbell with a notification preference on (notifRing, notifMotion)."""
    return await Memberships(db).wanting(doorbell_id, preference)


__all__ = ["CallingDoorbell", "Doorbell", "Member", "MemberOf", "people_wanting", "router"]
