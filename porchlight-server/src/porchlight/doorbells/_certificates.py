"""A doorbell's identity at IoT Core (Node's devicelink/certificates.js):
its certificate, signed from its own request and attached to its thing and
the device policy (module 8, the steps around it in _issuing.py), and every
certificate on its thing retired when the doorbell is deleted (module 7),
the thing with them.

Each certificate is deactivated first, so from that moment it can't connect
whatever happens to the rest; then detached from the thing and its
policies, which AWS needs before a delete and applies a moment late, so the
delete is retried for a while (Node's settled()).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends

from porchlight.shared.doorbell_link import DEFAULT_REGION
from porchlight.shared.resources import Resources, resources

if TYPE_CHECKING:
    from types_boto3_iot import IoTClient

log = logging.getLogger(__name__)

GONE = "ResourceNotFoundException"
EXISTS = "ResourceAlreadyExistsException"
REFUSED = "InvalidRequestException"
"""IoT Core's answer to a signing request it won't sign."""
STILL_ATTACHED = ("DeleteConflictException", "InvalidRequestException")
"""What AWS says while a detach it took a moment ago isn't seen yet."""
TRIES = 5
PAUSE = 1.5
"""Seconds before the second try; each later one waits that much longer (Node's)."""


@dataclass(frozen=True)
class Certificate:
    """A certificate IoT Core has just signed, active."""

    certificate_id: str
    arn: str
    pem: str


class SigningRefused(Exception):
    """IoT Core wouldn't sign the request: something wrong with it, which
    asking again won't mend. The message is IoT Core's."""


class Identities(Protocol):
    """What Doorbells asks of IoT Core's control plane. An Adapter (GoF): the
    purge and the issuing see these calls, not AWS, and the tests record them."""

    async def sign(self, csr: str) -> Certificate:
        """A certificate for the doorbell's signing request, active. Raises
        SigningRefused for a request IoT Core won't sign, anything else for a
        failure that may pass."""
        ...

    async def attach(self, thing_name: str, certificate_arn: str, policy: str) -> None:
        """Makes the thing if it isn't there, and attaches the certificate to
        the policy (what it may do at all) and to the thing (the policy allows
        a connection only under its thing's name)."""
        ...

    async def retire(self, certificate_arn: str, thing_name: str) -> None:
        """One certificate, out of service for good. Raises if it won't go."""
        ...

    async def retire_all(self, thing_name: str, *, keep: str | None = None, keep_thing: bool = False) -> int:
        """Retires every certificate of the thing and deletes the thing; with
        `keep`, every certificate but that one, and the thing stays; with
        `keep_thing` (a re-mint: the re-flashed doorbell comes back as the same
        thing), every certificate, and the thing stays. How many certificates
        went. A certificate that won't go is logged and the rest go on;
        anything else (AWS unreachable) raises."""
        ...


def code_of(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code", "ClientError"))
    return type(error).__name__


class IotIdentities:
    def __init__(self, client: IoTClient, *, pause: float = PAUSE) -> None:
        self._client = client
        self._pause = pause

    async def sign(self, csr: str) -> Certificate:
        try:
            issued = await self._call(
                self._client.create_certificate_from_csr, certificateSigningRequest=csr, setAsActive=True
            )
        except ClientError as error:
            if code_of(error) == REFUSED:
                message = str(error.response.get("Error", {}).get("Message", error))
                raise SigningRefused(message) from error
            raise
        return Certificate(
            certificate_id=issued.get("certificateId", ""),
            arn=issued.get("certificateArn", ""),
            pem=issued.get("certificatePem", ""),
        )

    async def attach(self, thing_name: str, certificate_arn: str, policy: str) -> None:
        try:
            await self._call(self._client.describe_thing, thingName=thing_name)
        except ClientError as error:
            if code_of(error) != GONE:
                raise
            try:
                await self._call(self._client.create_thing, thingName=thing_name)
            except ClientError as made:
                # Made by a request a moment ahead of this one.
                if code_of(made) != EXISTS:
                    raise
        await self._call(self._client.attach_policy, policyName=policy, target=certificate_arn)
        await self._call(self._client.attach_thing_principal, thingName=thing_name, principal=certificate_arn)

    async def retire(self, certificate_arn: str, thing_name: str) -> None:
        await self._retire(certificate_arn, thing_name)

    async def retire_all(self, thing_name: str, *, keep: str | None = None, keep_thing: bool = False) -> int:
        retired = 0
        for arn in await self._certificates_of(thing_name):
            if arn == keep:
                continue
            try:
                await self._retire(arn, thing_name)
                retired += 1
            except (BotoCoreError, ClientError) as error:
                log.error(
                    "IoT: could not retire %s... of %s: %s %s",
                    arn.rsplit("/", 1)[-1][:10],
                    thing_name,
                    code_of(error),
                    error,
                )
        if keep is None and not keep_thing:
            await self._settled(lambda: self._call(self._client.delete_thing, thingName=thing_name))
        return retired

    async def _certificates_of(self, thing_name: str) -> list[str]:
        found: list[str] = []
        token: str | None = None
        try:
            while True:
                if token:
                    page = await self._call(
                        self._client.list_thing_principals, thingName=thing_name, nextToken=token
                    )
                else:
                    page = await self._call(self._client.list_thing_principals, thingName=thing_name)
                found += [arn for arn in page.get("principals", []) if ":cert/" in arn]
                token = page.get("nextToken")
                if not token:
                    return found
        except ClientError as error:
            if code_of(error) == GONE:
                return []
            raise

    async def _retire(self, arn: str, thing_name: str) -> None:
        certificate_id = arn.rsplit("/", 1)[-1]
        await self._call(self._client.update_certificate, certificateId=certificate_id, newStatus="INACTIVE")
        try:
            await self._call(self._client.detach_thing_principal, thingName=thing_name, principal=arn)
        except ClientError as error:
            if code_of(error) != GONE:
                raise
        attached = await self._call(self._client.list_attached_policies, target=arn)
        for policy in attached.get("policies", []):
            if name := policy.get("policyName"):
                await self._call(self._client.detach_policy, policyName=name, target=arn)
        await self._settled(lambda: self._call(self._client.delete_certificate, certificateId=certificate_id))

    async def _settled(self, call: Callable[[], Awaitable[object]]) -> None:
        """Runs `call` until AWS stops saying something is still attached.
        "Not found" means there was nothing to do."""
        for attempt in range(1, TRIES + 1):
            try:
                await call()
                return
            except ClientError as error:
                if code_of(error) == GONE:
                    return
                if code_of(error) not in STILL_ATTACHED or attempt == TRIES:
                    raise
                await asyncio.sleep(self._pause * attempt)

    @staticmethod
    async def _call[**P, T](method: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        return await asyncio.to_thread(method, *args, **kwargs)


class NoIdentities:
    """Without IoT Core (IOT_DATA_ENDPOINT unset): no doorbell has an identity
    there, and none is issued one (_issuing.py answers before asking)."""

    async def sign(self, csr: str) -> Certificate:
        raise RuntimeError("IoT Core is not set up on this server")

    async def attach(self, thing_name: str, certificate_arn: str, policy: str) -> None:
        raise RuntimeError("IoT Core is not set up on this server")

    async def retire(self, certificate_arn: str, thing_name: str) -> None:
        return None

    async def retire_all(self, thing_name: str, *, keep: str | None = None, keep_thing: bool = False) -> int:
        return 0


def _identities(r: Resources) -> Identities:
    if not r.settings.iot_data_endpoint:
        return NoIdentities()
    # Stubs are installed for the services used, so the others' overloads are unknown.
    client: IoTClient = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "iot",
        region_name=r.settings.aws_region or DEFAULT_REGION,
        config=Config(connect_timeout=5, read_timeout=10, retries={"mode": "standard", "max_attempts": 3}),
    )
    return IotIdentities(client)


def identities(r: Annotated[Resources, Depends(resources)]) -> Identities:
    """For a route: this app's link to IoT Core's control plane (made once)."""
    return r.per_app(_identities)
