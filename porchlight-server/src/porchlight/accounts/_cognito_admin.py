"""Cognito's admin calls, for what this server does to a person's identities
there (Node's services/identity.js): ending their sessions (signing out
everywhere) and deleting them (deleting the account). Checking a sign-in
needs neither; these two are the only calls that need AWS permissions
(the task role's, on the user pool: server.tf).
"""

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Annotated, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends

from porchlight.accounts._cli_credentials import cli_session
from porchlight.shared.resources import Resources, resources

if TYPE_CHECKING:
    from types_boto3_cognito_idp import CognitoIdentityProviderClient

log = logging.getLogger(__name__)


class CognitoAdmin(Protocol):
    """What Accounts asks of Cognito. An Adapter (GoF) over its admin API: the
    routes see these two calls, and the tests record them."""

    async def sign_out(self, usernames: Sequence[str]) -> None:
        """Ends every session of each identity: their refresh tokens stop
        working. Never raises: a failure is logged, since signedOutAt has
        already shut them out here."""
        ...

    async def delete(self, usernames: Sequence[str]) -> None:
        """Deletes each identity. One that's already gone counts as done; any
        other failure raises, so the account isn't deleted here while it
        still exists there (it would come back, empty, at the next sign-in)."""
        ...


def _code(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code", "ClientError"))
    return type(error).__name__


class AwsCognitoAdmin:
    def __init__(self, client: CognitoIdentityProviderClient, pool_id: str) -> None:
        self._client = client
        self._pool_id = pool_id

    async def sign_out(self, usernames: Sequence[str]) -> None:
        for username in usernames:
            try:
                await asyncio.to_thread(
                    self._client.admin_user_global_sign_out, UserPoolId=self._pool_id, Username=username
                )
            except (BotoCoreError, ClientError) as error:
                if _code(error) != "UserNotFoundException":
                    log.error(
                        "Identity: could not sign %s out at Cognito: %s %s", username, _code(error), error
                    )

    async def delete(self, usernames: Sequence[str]) -> None:
        for username in usernames:
            try:
                await asyncio.to_thread(
                    self._client.admin_delete_user, UserPoolId=self._pool_id, Username=username
                )
            except ClientError as error:
                if _code(error) != "UserNotFoundException":
                    raise


class NoCognitoAdmin:
    """Without Cognito configured, nobody there to sign out or delete (Node's `if (!cognito) return`)."""

    async def sign_out(self, usernames: Sequence[str]) -> None:
        return None

    async def delete(self, usernames: Sequence[str]) -> None:
        return None


def _cognito_admin(r: Resources) -> CognitoAdmin:
    pool = r.settings.cognito_user_pool_id
    if pool is None:
        return NoCognitoAdmin()
    if r.settings.cognito_admin_via_cli and r.settings.aws_profile:
        session = cli_session(r.settings.aws_profile)
    else:
        session = boto3.Session()
    # Stubs are installed for the services used, so the others' overloads are unknown.
    client: CognitoIdentityProviderClient = session.client(  # pyright: ignore[reportUnknownMemberType]
        "cognito-idp",
        region_name=pool.split("_")[0],
        config=Config(connect_timeout=5, read_timeout=10, retries={"mode": "standard", "max_attempts": 3}),
    )
    return AwsCognitoAdmin(client, pool)


def cognito_admin(r: Annotated[Resources, Depends(resources)]) -> CognitoAdmin:
    """For a route: this app's Cognito admin (made once, on first use)."""
    return r.per_app(_cognito_admin)
