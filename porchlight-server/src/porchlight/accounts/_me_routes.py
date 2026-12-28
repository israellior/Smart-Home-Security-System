"""A person's own page (Node's /api/auth/me): who they are, and their name,
which greetings use and the people they share a doorbell with see. Moved
from Node in module 7 (2026-12-28), Node's words. Deleting the account and
signing out everywhere are here too, but in the removals package: both reach
into other modules (their doorbells, their browsers' push subscriptions).
"""

from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, HTTPException

from porchlight.accounts._people import People
from porchlight.accounts._signin import SignedIn
from porchlight.shared.database import js_length, js_trim
from porchlight.shared.resources import Document, Resources, resources

NOT_FOUND = "User not found"
EMPTY_NAME = "Your name cannot be empty"
MAX_NAME = 100
TOO_LONG = f"Name must be at most {MAX_NAME} characters"

router = APIRouter(prefix="/api/auth")

TheResources = Annotated[Resources, Depends(resources)]
JsonBody = Annotated[Any, Body()]


def public_user(document: Document) -> dict[str, object]:
    """Node's publicUser: the id, the name and the email; a field the
    document lacks isn't sent (JSON leaves out what's undefined)."""
    user: dict[str, object] = {"id": str(document["_id"])}
    for field in ("name", "email"):
        if field in document:
            user[field] = document[field]
    return {"user": user}


@router.get("/me")
async def me(caller: SignedIn, r: TheResources) -> dict[str, object]:
    found = await People(r.db).profile(caller.user_id)
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return public_user(found)


@router.patch("/me")
async def rename_me(caller: SignedIn, r: TheResources, body: JsonBody = None) -> dict[str, object]:
    """A name, without the spaces around it, of at most 100 characters
    (counted as JavaScript counts them). Anything but an object is read as
    no name at all, as Node reads it (`req.body || {}`)."""
    fields = cast(dict[str, Any], body) if isinstance(body, dict) else {}
    name: object = fields.get("name")
    if not isinstance(name, str) or not js_trim(name):
        raise HTTPException(status_code=400, detail=EMPTY_NAME)
    if js_length(js_trim(name)) > MAX_NAME:
        raise HTTPException(status_code=400, detail=TOO_LONG)
    found = await People(r.db).rename(caller.user_id, js_trim(name))
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return public_user(found)
