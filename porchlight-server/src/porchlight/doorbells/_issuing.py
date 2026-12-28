"""Issuing a doorbell its IoT Core certificate, in exchange for its
credential: Node's devicelink/certificates.js, issueCertificate (module 8).

The doorbell makes its own key and sends only a signing request, so the
private key never leaves it: not to us, not to AWS, not onto the card. This
has the request signed by IoT Core, makes sure the doorbell's thing exists,
and attaches both (_certificates.py).

The credential stays the root of trust. A certificate is derived from it,
and whatever takes the credential away (the doorbell deleted, or minted
again) retires the certificate too. A stolen credential gains nothing here
it didn't already have: it already speaks for the doorbell everywhere else.

One live certificate per doorbell. Each new one retires the last, but only
once it is attached and working, so a failure halfway leaves the old one in
place. And at most one every ISSUE_EVERY, claimed in the write itself, so a
doorbell stuck asking, or someone asking with its credential, can't mint a
pile of them; given back when the failure is ours.

A choice made differently from Node: retiring the older certificates
failing (IoT Core unreachable a moment after it signed) is logged, and the
doorbell still gets its new one, where Node answers 503 with the new
certificate already attached and the claim kept, so the doorbell's next ask
is refused for ten minutes. The older ones go at its next certificate.
"""

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast

from porchlight.doorbells._certificates import Identities, SigningRefused, code_of
from porchlight.doorbells._doorbells import Doorbells
from porchlight.shared.database import js_length, js_trim, now
from porchlight.shared.doorbell_link import endpoint_host
from porchlight.shared.resources import Document, Resources

log = logging.getLogger(__name__)

ISSUE_EVERY = timedelta(minutes=10)

MAX_CSR_CHARS = 4096
"""A P-256 or RSA-2048 request is well under a kilobyte or two."""

CSR_PEM = re.compile(
    r"-----BEGIN CERTIFICATE REQUEST-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE REQUEST-----\r?\n?"
)

NO_IOT = "This server does not connect doorbells through IoT Core"
NOT_A_REQUEST = "Expected a PEM certificate signing request in `csr`"
TOO_SOON = "This doorbell was issued a certificate moments ago"
REFUSED = "The signing request was refused: {}"


class CertificateRefused(Exception):
    """An answer the doorbell acts on as given: 400 a bug on the doorbell,
    429 wait for Retry-After, 503 this server doesn't do it."""

    def __init__(self, status: int, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


@dataclass(frozen=True)
class Issued:
    certificate: str
    """The PEM to connect with."""
    endpoint: str
    """Where to connect: IoT Core's data endpoint, without https://."""
    needs_video: bool
    """Whether its KVS channel and stream are still to be made (Live view),
    the certificate being what reaches them."""


async def issue_certificate(r: Resources, identities: Identities, device: Document, csr: object) -> Issued:
    """Issues the doorbell `device` (its whole document) a certificate for
    the signing request `csr`. Raises CertificateRefused for an answer the
    doorbell should act on as given, anything else for a failure that may
    pass (503, ask again later)."""
    policy, endpoint = r.settings.iot_device_policy, r.settings.iot_data_endpoint
    if policy is None or endpoint is None:
        raise CertificateRefused(503, NO_IOT)
    if (
        not isinstance(csr, str)
        or js_length(csr) > MAX_CSR_CHARS
        or not CSR_PEM.fullmatch(js_trim(csr) + "\n")
    ):
        raise CertificateRefused(400, NOT_A_REQUEST)

    doorbells = Doorbells(r.db)
    doorbell_id = device["_id"]
    thing_name: str = device["deviceId"]
    at = now()
    previous = device.get("iotCertificateIssuedAt")
    previous = previous if isinstance(previous, datetime) else None
    if not await doorbells.claim_certificate(doorbell_id, at=at, every=ISSUE_EVERY):
        since = at - previous if previous is not None else timedelta(0)
        wait = max(1, math.ceil((ISSUE_EVERY - since).total_seconds()))
        raise CertificateRefused(429, TOO_SOON, retry_after=wait)

    async def give_back() -> None:
        try:
            await doorbells.give_back_certificate(doorbell_id, at=at, previous=previous)
        except Exception as error:  # the claim lapses in ten minutes anyway
            log.warning("IoT: could not give back %s's certificate claim: %s", thing_name, error)

    try:
        issued = await identities.sign(csr)
    except SigningRefused as refused:
        await give_back()
        raise CertificateRefused(400, REFUSED.format(refused)) from refused
    except Exception:
        await give_back()
        raise

    try:
        await identities.attach(thing_name, issued.arn, policy)
    except Exception:
        # Active but not attached, it is good for nothing, and mustn't be
        # left lying about, live.
        try:
            await identities.retire(issued.arn, thing_name)
        except Exception as error:  # logged; the doorbell's answer is the 503 either way
            log.error(
                "IoT: could not retire half-issued certificate for %s: %s %s",
                thing_name,
                code_of(error),
                error,
            )
        await give_back()
        raise

    await doorbells.certificate_issued(doorbell_id, issued.certificate_id)

    # Only now the old ones: the doorbell holds a working certificate before
    # its last one stops working.
    try:
        retired = await identities.retire_all(thing_name, keep=issued.arn)
    except Exception as error:  # see the module's docstring
        log.error("IoT: could not retire %s's older certificates: %s %s", thing_name, code_of(error), error)
        retired = 0
    log.info(
        "IoT: certificate %s... issued to %s%s",
        issued.certificate_id[:10],
        thing_name,
        f", {retired} older one(s) retired" if retired else "",
    )
    video = device.get("video")
    has_channel = isinstance(video, dict) and bool(cast(Document, video).get("channelArn"))
    return Issued(certificate=issued.pem, endpoint=endpoint_host(endpoint), needs_video=not has_channel)
