"""The three routes: deleting a doorbell (Node's deleteDevice), deleting an
account (deleteAccount) and signing out everywhere (signOutEverywhere), with
Node's checks in Node's order and its words.
"""

import logging
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse

from porchlight import accounts, doorbells, notifications
from porchlight.removals._purge import ThePurge
from porchlight.shared.database import now
from porchlight.shared.redis import EndUser
from porchlight.shared.resources import Resources, resources

log = logging.getLogger(__name__)

RECENT_SIGN_IN = timedelta(minutes=10)
"""Deleting the account asks for a sign-in this recent rather than a
password: someone who signs in with Google or a passkey has none to give."""

SIGN_IN_AGAIN = "Sign in again to delete your account"
USER_NOT_FOUND = "User not found"
CANNOT_DELETE = "Your account could not be deleted right now. Try again in a minute."
ACCOUNT_DELETED = "Account deleted"

router = APIRouter()

TheResources = Annotated[Resources, Depends(resources)]
TheCognitoAdmin = Annotated[accounts.CognitoAdmin, Depends(accounts.cognito_admin)]


@router.delete("/api/devices/{device}", status_code=204)
async def delete_doorbell(caller: doorbells.OwnerOf, purge: ThePurge) -> Response:
    """For everyone it's shared with, clips included. Owner only."""
    await purge.doorbell(caller.doorbell)
    return Response(status_code=204)


@router.delete("/api/auth/me", status_code=204)
async def delete_account(
    caller: accounts.SignedIn, r: TheResources, purge: ThePurge, cognito: TheCognitoAdmin
) -> Response:
    """The account, and with it every doorbell it owns, for everyone those
    are shared with, exactly as deleting each would. Doorbells it was only a
    member of stay, without this person.

    Proof it's really them is a sign-in moments ago; the app sends anyone
    whose is older through the sign-in page again (`reauthenticate`). A 403,
    not a 401, which the app would read as "this session is over". Cognito
    first: an account deleted here but still there would come back, empty,
    at the next sign-in. Then the owned doorbells, so a failure partway leaves
    an account that can try again rather than doorbells whose owner is gone."""
    if now() - caller.auth_time > RECENT_SIGN_IN:
        return JSONResponse({"error": SIGN_IN_AGAIN, "reauthenticate": True}, status_code=403)
    usernames = await accounts.identities_of(r.db, caller.user_id)
    if usernames is None:
        raise HTTPException(status_code=404, detail=USER_NOT_FOUND)
    try:
        await cognito.delete(usernames)
    except Exception as error:  # any failure: nothing here is deleted yet
        log.error(
            "Could not delete %s's Cognito identities: %s %s", caller.user_id, type(error).__name__, error
        )
        raise HTTPException(status_code=503, detail=CANNOT_DELETE) from error

    for doorbell in await doorbells.owned_by(r.db, caller.user_id):
        await purge.doorbell(doorbell)
    await doorbells.leave_everything(r.db, caller.user_id)
    await notifications.forget_person(r.db, caller.user_id)
    await accounts.delete_person(r.db, caller.user_id)
    await r.orders.give(EndUser(user=caller.user_id, reason=ACCOUNT_DELETED))
    return Response(status_code=204)


@router.post("/api/auth/sign-out-everywhere", status_code=204)
async def sign_out_everywhere(
    caller: accounts.SignedIn, r: TheResources, cognito: TheCognitoAdmin
) -> Response:
    """Every session this person has ends, this one included: the answer to
    "I think someone has my login". At once, here (signedOutAt); their open
    sockets close; their browsers' push subscriptions go, since each would
    go on showing alerts without ever presenting a token. Cognito is told
    last, so the refresh tokens stop there too; that part may fail without
    anyone staying in. A viewer URL already handed out lapses by itself."""
    usernames = await accounts.sign_out_everywhere(r.db, caller.user_id)
    await notifications.forget_person(r.db, caller.user_id)
    await r.orders.give(EndUser(user=caller.user_id))
    if usernames is not None:
        await cognito.sign_out(usernames)
    return Response(status_code=204)
