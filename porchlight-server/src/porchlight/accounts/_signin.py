"""The sign-in check for every user route, as Node's requireAuth does it.

"Authorization: Bearer <access token>" → the token checked → the person
found or linked → refused if they signed out everywhere after that sign-in.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from bson import ObjectId
from fastapi import Depends, Header, HTTPException

from porchlight.accounts._people import CognitoUsers, People, identify
from porchlight.accounts._tokens import AccessTokens
from porchlight.shared.resources import Resources, resources

MISSING = "Missing or malformed Authorization header"
INVALID = "Invalid or expired token"


@dataclass(frozen=True)
class Caller:
    """Who is calling, once their token has been checked."""

    user_id: ObjectId
    auth_time: datetime
    """When they signed in, for what an old session must not do (deleting the account)."""


def _access_tokens(r: Resources) -> AccessTokens | None:
    pool, client = r.settings.cognito_user_pool_id, r.settings.cognito_client_id
    if pool is None or client is None:
        return None
    return AccessTokens(pool_id=pool, client_id=client, http=r.http)


def _cognito_users(r: Resources) -> CognitoUsers | None:
    pool = r.settings.cognito_user_pool_id
    return CognitoUsers(region=pool.split("_")[0], http=r.http) if pool else None


async def current_user(
    r: Annotated[Resources, Depends(resources)],
    authorization: Annotated[str | None, Header()] = None,
) -> Caller:
    """A FastAPI dependency: the caller, or a 401 with Node's words."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme != "Bearer" or not token:
        raise HTTPException(status_code=401, detail=MISSING)
    caller = await signed_in(r, token)
    if caller is None:
        raise HTTPException(status_code=401, detail=INVALID)
    return caller


async def signed_in(r: Resources, token: str) -> Caller | None:
    """Whose access token this is, or None when it isn't one this server
    accepts: refused, of someone who signed out everywhere since, or with
    Cognito not configured. For the browsers' socket, whose hello carries
    the token (Node's verifyUserToken). Raises when the failure is the
    server's (the database, Cognito's keys), never as a refusal."""
    tokens, cognito = r.per_app(_access_tokens), r.per_app(_cognito_users)
    if tokens is None or cognito is None:
        return None
    access = await tokens.verify(token)
    if access is None:
        return None
    person = await identify(access, token, People(r.db), cognito)
    if person is None:
        return None
    if person.signed_out_at and access.auth_time < person.signed_out_at:
        return None
    return Caller(user_id=person.id, auth_time=access.auth_time)


SignedIn = Annotated[Caller, Depends(current_user)]
"""For a route's parameters: `caller: SignedIn`."""
