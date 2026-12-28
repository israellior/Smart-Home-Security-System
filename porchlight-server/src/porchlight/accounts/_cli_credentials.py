"""Only for the bench: AWS credentials from the AWS CLI, for Cognito's admin
calls (COGNITO_ADMIN_VIA_CLI). Never used in AWS, where the task role signs.

The bench's test user pool is real, and its admin calls need someone's real
credentials: the `aws login` session the contract tests use. They're read
through `aws configure export-credentials`, as the tests' harness reads them
(contract-tests/harness/people.py), not by botocore itself: `aws login`
credentials last 15 minutes, and each refresh retires the token it used, so
an SDK refreshing on its own can break the CLI's next refresh (and Node's).
"""

import json
import subprocess
from datetime import UTC, datetime, timedelta

import boto3
import botocore.session
from botocore.credentials import CredentialProvider, RefreshableCredentials


def cli_session(profile: str) -> boto3.Session:
    """A session whose credentials come from the CLI for `profile`, ahead of
    the environment's (the bench's stand-in keys)."""
    session = botocore.session.get_session()
    resolver = session.get_component("credential_provider")
    resolver.insert_before("env", AwsCli(profile))
    return boto3.Session(botocore_session=session)


class AwsCli(CredentialProvider):
    """Credentials from `aws configure export-credentials`, asked for again two
    minutes before they expire (botocore's default, 15, is all they last)."""

    METHOD = "aws-cli-export-credentials"
    CANONICAL_NAME = "AwsCli"

    def __init__(self, profile: str) -> None:
        super().__init__()
        self._profile = profile

    def load(self) -> RefreshableCredentials:
        return RefreshableCredentials.create_from_metadata(
            metadata=self.fetch(),
            refresh_using=self.fetch,
            method=self.METHOD,
            advisory_timeout=120,
            mandatory_timeout=60,
        )

    def fetch(self) -> dict[str, str | None]:
        # The CLI found on PATH, with a fixed command and the bench's own
        # profile name (a list, no shell): nothing anyone sends reaches it.
        done = subprocess.run(  # noqa: S603
            ["aws", "configure", "export-credentials", "--profile", self._profile, "--format", "process"],  # noqa: S607
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"The AWS CLI gave no credentials for the {self._profile} profile. "
                f"Run `aws login --profile {self._profile}`. {done.stderr.strip()}"
            )
        answer = json.loads(done.stdout)
        expiry = answer.get("Expiration") or (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        return {
            "access_key": answer["AccessKeyId"],
            "secret_key": answer["SecretAccessKey"],
            "token": answer.get("SessionToken"),
            "expiry_time": expiry,
        }
