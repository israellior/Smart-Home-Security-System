"""Makes people for the tests, in the test user pool (infra/terraform/contract-tests.tf).

Each one is made through Cognito's admin API with a verified email and a
random password, then signed in with the admin password flow, which is the
one flow the pool's client allows. Everyone made is deleted when the run
ends, and anyone left over from a run that crashed is deleted at the start
of the next. So the pool stays empty, and no password outlives the run.

Every person counts as one of the month's active users in Cognito, and
10,000 a month are free, so tests share a person where they can.
"""

import json
import secrets
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

import boto3
import botocore.session
from botocore.credentials import CredentialProvider, RefreshableCredentials

from harness import bench
from harness.doorbells import random_id

_LEFTOVER_AGE = timedelta(hours=1)
"""Older than this, a person is a leftover; younger, they may belong to a run still going."""


@dataclass(frozen=True)
class Person:
    """Someone signed in to the test user pool, as the app would be after Cognito's sign-in page."""

    username: str
    """Cognito's own name for them, used for the admin calls."""

    email: str
    name: str

    password: str = field(repr=False)
    """Random, made for this run, and gone when they are deleted."""

    access_token: str = field(repr=False)

    @property
    def authorization(self) -> str:
        return f"Bearer {self.access_token}"


class People:
    """The test user pool, through Cognito's admin API."""

    def __init__(self) -> None:
        self._pool = _required(bench.COGNITO_USER_POOL_ID, "the test user pool's id")
        self._client_id = _required(bench.COGNITO_CLIENT_ID, "the test user pool's client id")
        # A pool's id starts with its region: eu-west-1_AbC123.
        region = self._pool.split("_", 1)[0]
        self._cognito = _aws_session().client("cognito-idp", region_name=region)
        self._made: list[str] = []

    def sign_up(self) -> Person:
        """Someone who has just signed up, with their email verified, and signed in."""
        return self._make(email_verified=True)

    def with_unverified_email(self) -> Person:
        """Someone whose email Cognito has not verified, signed in."""
        return self._make(email_verified=False)

    def sign_in_again(self, person: Person) -> Person:
        """The same person signing in again: a new token, with a new sign-in time."""
        return replace(person, access_token=self._sign_in(person.username, person.password))

    def exists_at_cognito(self, person: Person) -> bool:
        """Whether Cognito still has this person."""
        try:
            self._cognito.admin_get_user(UserPoolId=self._pool, Username=person.username)
            return True
        except self._cognito.exceptions.UserNotFoundException:
            return False

    def delete_leftovers(self) -> None:
        cutoff = datetime.now(UTC) - _LEFTOVER_AGE
        for page in self._cognito.get_paginator("list_users").paginate(UserPoolId=self._pool):
            for user in page["Users"]:
                if user["UserCreateDate"] < cutoff:
                    self._delete(user["Username"])

    def delete_everyone_made(self) -> None:
        for username in self._made:
            try:
                self._delete(username)
            except Exception as e:  # one failure mustn't keep the rest
                print(f"Could not delete test person {username} (the next run will): {e}", file=sys.stderr)

    def _make(self, *, email_verified: bool) -> Person:
        tag = random_id(10)
        email = f"ct-{tag}@example.com"
        name = f"Contract Test {tag}"
        password = _random_password()

        created = self._cognito.admin_create_user(
            UserPoolId=self._pool,
            Username=email,
            TemporaryPassword=_random_password(),
            MessageAction="SUPPRESS",
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": str(email_verified).lower()},
                {"Name": "name", "Value": name},
            ],
        )
        username = created["User"]["Username"]
        self._made.append(username)

        self._cognito.admin_set_user_password(
            UserPoolId=self._pool, Username=username, Password=password, Permanent=True
        )
        return Person(username, email, name, password, self._sign_in(username, password))

    def _sign_in(self, username: str, password: str) -> str:
        answer = self._cognito.admin_initiate_auth(
            UserPoolId=self._pool,
            ClientId=self._client_id,
            AuthFlow="ADMIN_USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": username, "PASSWORD": password},
        )
        return answer["AuthenticationResult"]["AccessToken"]

    def _delete(self, username: str) -> None:
        # Gone already means a test deleted them, which is fine.
        with suppress(self._cognito.exceptions.UserNotFoundException):
            self._cognito.admin_delete_user(UserPoolId=self._pool, Username=username)


def _random_password() -> str:
    return secrets.token_urlsafe(24)


def _required(value: str | None, what: str) -> str:
    if not value:
        raise RuntimeError(f"No {what} is configured. See step 0 of the bench in contract-tests/README.md.")
    return value


def _aws_session() -> boto3.Session:
    """With a profile (a laptop), the AWS CLI hands over the credentials;
    without one (CI), the SDK's usual search.

    Why the CLI: `aws login` credentials last 15 minutes, and each refresh
    retires the refresh token it used. Refreshed by an SDK itself (Java's and
    Terraform's Go, 2026-12-08), a second refresh with the retired token
    failed with "invalid grant". The CLI refreshes them reliably.
    """
    if not bench.AWS_PROFILE:
        return boto3.Session()
    session = botocore.session.get_session()
    session.get_component("credential_provider").insert_before("env", _AwsCli(bench.AWS_PROFILE))
    return boto3.Session(botocore_session=session)


class _AwsCli(CredentialProvider):
    """Credentials from `aws configure export-credentials`, asked for again before they expire.

    botocore refreshes when under 15 minutes are left, and `aws login`
    credentials only last 15 minutes, so with its defaults it would ask the
    CLI before almost every call. Two minutes ahead is plenty.
    """

    METHOD = "aws-cli-export-credentials"

    def __init__(self, profile: str) -> None:
        super().__init__()
        self._profile = profile

    def load(self) -> RefreshableCredentials:
        return RefreshableCredentials.create_from_metadata(
            metadata=self._fetch(),
            refresh_using=self._fetch,
            method=self.METHOD,
            advisory_timeout=120,
            mandatory_timeout=60,
        )

    def _fetch(self) -> dict[str, str | None]:
        done = subprocess.run(
            ["aws", "configure", "export-credentials", "--profile", self._profile, "--format", "process"],
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"The AWS CLI gave no credentials for the {self._profile} profile. "
                f"Run `aws login --profile {self._profile}`.\n{done.stderr.strip()}"
            )
        answer = json.loads(done.stdout)
        expiry = answer.get("Expiration") or (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        return {
            "access_key": answer["AccessKeyId"],
            "secret_key": answer["SecretAccessKey"],
            "token": answer.get("SessionToken"),
            "expiry_time": expiry,
        }
